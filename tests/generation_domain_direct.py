"""Paid canary profiles, original SQL receipts and immutable direct Takes."""
from shared import db, direct_channel, direct_design, direct_execution, direct_story, direct_takes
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
    from shared.errors import OperationError
    from shared.direct_media import MediaIntent

    if name == 'image_then_video':
        from live_generation_workflow import blocker
        return blocker('design_video')
    if name == 'image_parallel_chain':
        try:
            offer = direct_channel.current().resolve('image', 'seedream-5.0-pro')
            for mode, count in (('text_to_image', 0), ('batch_edit_image', 1)):
                offer.policy_for(MediaIntent(mode, '陶瓷花瓶', '2048x2048', '1:1'), reference_images=count)
        except (ValueError, OperationError):
            return dict(code='unavailable_batch_edit', stage='image_reference')
        return None
    from generation_duration import DURATIONS
    if name in DURATIONS:
        goal = DURATIONS[name]
        try:
            goal.validate_offer(direct_channel.current())
        except (ValueError, OperationError):
            return dict(code='unavailable_video_profile', stage='video', duration_sec=goal.seconds,
                        enable_audio=goal.audio, route=goal.route)
        return None
    return None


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
    from generation_duration import DURATIONS, profile
    duration = DURATIONS.get(name)
    results = []
    for role, phase in stages(name):
        if phase == 'repair':
            continue  # Only a completed first Take can be marked for repair.
        settings = state['generation_settings'][role]
        offer = direct_channel.current().resolve(role, settings['model'], settings.get('provider'))
        route = offer.route
        if not duration and route.ref.route_id != {'image':'ark-image', 'video':'ark-video'}[role]:
            raise ValueError('验收需选用 Seedream 或 sed2 的已验证直连路线')
        targets = ([d['design_id'] for d in state['design_image_stage']] if role == 'image' else ['shot_01'])
        if name == 'image_then_video' and role == 'video':
            if unsupported_goal(name):
                raise ValueError('当前路线无法使用这组参考素材或接续关系')
            index = direct_story._index(state)
            if direct_story.select(state, phase, targets) != (role, tuple(targets)):
                raise ValueError('验收只接受原始镜头')
            row = index[targets[0]][1]
            parent = direct_design.linked(row, index)
            if parent['status'] != 'pending' or parent.get('takes') or parent.get('local_path'):
                raise ValueError('验收需要尚未生成的原始定妆图')
            intent = direct_story.design_intent(state, row, route, root)
            offer.policy_for(intent, reference_images=1)
            results.append(dict(domain=role, route=route.ref.route_id, model=route.model, provider=route.provider,
                                price_version=route.price_version, targets=targets, mode=intent.mode,
                                parent=parent['design_id']))
            continue
        story = direct_story.build(state, manifest, root, run_id=state['run_id'], phase=phase,
                                   shot_ids=targets, owner_id=case['uid'], conversation_id=case['cid'],
                                   route=route, policy_for=offer.policy_for, ttl_seconds=offer.ttl_seconds)
        # References between future targets cannot be replaced by unrelated attachments.
        chain = name == 'image_parallel_chain'
        if chain and (sorted(targets) != ['child','parent','sibling'] or story.asset_ids
                      or story.plans[0].reference is None
                      or story.plans[0].reference.identity() != {'source':'batch_design','target':'parent'}):
            raise ValueError('同批父图必须是唯一的编辑参考')
        original = profile(name, story, state) if duration else {}
        if chain:
            from shared.direct_batch import compile_batch
            batch = compile_batch(story.plans)
            original.update(quote_digest=batch.quote_digest, quoted_units=batch.units,
                            target_units=dict(zip(batch.targets, batch.amounts, strict=True)))
        for plan in story.plans:
            intent = plan.intent
            if duration:
                continue
            spec = (intent.mode, intent.resolution, intent.aspect_ratio)
            if role == 'image':
                mode = 'batch_edit_image' if chain and plan.target == 'child' else 'text_to_image'
                if spec != (mode, '2048x2048', '1:1'):
                    raise ValueError('设计图验收需要 2048×2048 的 1:1 文生图')
            elif spec != ('text_to_video', '480p', '16:9') or intent.duration_sec != 4 or intent.enable_audio is not False:
                raise ValueError('视频验收需要 4 秒、480p、16:9 的静音文生视频')
        results.append(dict(domain=role, route=route.ref.route_id, model=route.model, provider=route.provider,
                            price_version=route.price_version, targets=sorted(targets), chain=chain, **original))
    return results


def verify_quote(quote, profiles, role, phase, targets, *, original=None):
    profile, = [p for p in profiles if p['domain'] == role]
    if (quote.get('direct') is not True or quote.get('phase') != phase or quote.get('domain') != role
            or any(quote.get(k) != profile[k] for k in ('provider','model','price_version'))
            or sorted(targets) != profile['targets'] or [i['id'] for i in quote['items']] != sorted(targets)
            or sum(credit_units(i['credits']) for i in quote['items']) != credit_units(quote['estimated_credits'])):
        raise RuntimeError('Original direct quote or exact targets changed')
    for item in quote['items']:
        spec = (item['mode'], item['resolution'], item['aspect_ratio'])
        if role == 'image':
            child = profile.get('chain') and item['id'] == 'child'
            mode = 'batch_edit_image' if child else 'text_to_image'
            valid = (not profile.get('chain') or credit_units(item['credits']) == profile['target_units'][item['id']])
            valid = (valid and item.get('parent_design_id') == ('parent' if child else None)
                     and spec == (mode,'2048x2048','1:1') and not item.get('references')
                     and not item.get('reference_asset_id') and not item.get('quality'))
        elif profile.get('mode') == 'design_to_video':
            valid = (spec == ('design_to_video','480p','16:9') and item['duration_sec'] == 4
                     and item['enable_audio'] is False and original and original['target'] == profile['parent']
                     and item.get('references') == [dict(kind='image', asset_id=original['asset_id'])])
        else:
            valid = (spec == ('text_to_video','480p','16:9')
                     and item['duration_sec'] == profile.get('duration_sec', 4)
                     and item['enable_audio'] is profile.get('enable_audio', False)
                     and not item.get('references') and not item.get('reference_asset_id')
                     and ('quoted_units' not in profile or credit_units(item['credits']) == profile['quoted_units']))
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
    cur.execute("""SELECT target,delivery_digest,attempt_id,credit_item_id,result_ref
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
                       charged_target=charge['target'], settled_units=charge['settled_units'], result_ref=link['result_ref'])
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
        mime = 'image/jpeg' if role == 'image' else 'video/mp4'
        if target == 'child' and role == 'image' and selected == ['child','parent','sibling']:
            mime = 'image/png'
        if (not asset or asset['media_type'] != mime
                or db.decode(asset['object_ref'])['sha256'] != r['delivery_digest']):
            raise RuntimeError('Direct asset differs from original settled bytes')
        assets.append(asset)
    return receipts, assets


def verify_takes(state, attempt, jobs):
    for target in attempt['selected']:
        _verify_take(state, attempt, jobs, target)
    if sorted(attempt['selected']) == ['child','parent','sibling']:
        index = {row['design_id']:row for row in state['design_image_stage']}
        ref, = index['child']['ref_images']
        if ref.get('stage_ref') != 'design:parent' or ref.get('local_path') != index['parent']['local_path']:
            raise RuntimeError('Child Take no longer points at the original parent')


def _verify_take(state, attempt, jobs, target):
    role = attempt['domain']
    group, field = ('design_image_stage','design_id') if role == 'image' else ('video_shots','shot_id')
    row, = [r for r in state[group] if r[field] == target]
    history = [j for j in jobs if j['domain'] == role and target in j['selected']]
    takes = row['takes']
    if (len(history) != (2 if attempt['phase'] == 'repair' else 1) or len(takes) != len(history)
            or row['status'] != 'completed' or row['active_take_index'] != len(takes)-1):
        raise RuntimeError('Direct Take count or current version changed')
    for version, (job, take) in enumerate(zip(history, takes, strict=True), start=1):
        receipt, = [r for r in job['provider_receipts'] if r['item_id'] == target]
        if (take['version'] != version or take['asset_id'] != direct_takes.asset_id(job['job_id'], target)
                or take['media_job_id'] != job['job_id'] or take['task_id'] != receipt['request_key']
                or take['sha256'] != receipt['delivery_digest']):
            raise RuntimeError('Original Take identity or bytes changed during repair')
    attempt['take_version'] = takes[-1]['version']


def reviewed_original(report):
    """Recover a single already delivered and explicitly reviewed image, never a future asset."""
    image, = [job for job in report['jobs'] if job['domain'] == 'image']
    target, = image['selected']
    artifact, = image['artifacts']
    receipt, = image['provider_receipts']
    review = report['design_receipt']
    aid = direct_takes.asset_id(image['job_id'], target)
    if (not image['budget_verified_completed'] or image['state'] != 'completed'
            or review['target'] != target or review['job_id'] != image['job_id']
            or not review['turn_id'] or review['read_by_stage_fixture'] is not True
            or artifact['id'] != aid or artifact['sha256'] != receipt['delivery_digest']
            or (artifact['width'], artifact['height']) != (2048, 2048)
            or not 32 < artifact['bytes'] <= 8 * 1024 * 1024):
        raise RuntimeError('Original reviewed Take or exact image bytes changed')
    return dict(target=target, asset_id=aid, sha256=artifact['sha256'], size=artifact['bytes'])


def verify_design_reference(cur, case, report, attempt):
    from shared import direct_snapshot
    source = reviewed_original(report)
    target, = attempt['selected']
    jid, aid, rid = attempt['job_id'], attempt['approval_id'], report['run_id']
    cur.execute("""SELECT JSON_EXTRACT(payload,'$._direct_snapshot') AS original
                   FROM media_jobs WHERE id=%s AND owner_id=%s AND conversation_id=%s
                   AND run_id=%s AND is_deleted=0 AND JSON_STORAGE_SIZE(payload)<=1048576 LIMIT 1""",
                (jid, case['uid'], case['cid'], rid))
    snapshot = db.decode(cur.fetchone()['original'])
    batch, inputs = direct_snapshot._approved(snapshot, attempt['quote_digest'])
    (intent, refs), = inputs
    ref, = refs
    execution = batch.execution(target, approval_id=aid, job_id=jid, order_key='direct.'+aid, lease='0'*32)
    cur.execute("""SELECT binding FROM direct_execution_bindings FORCE INDEX(uk_direct_attempt)
                   WHERE attempt_id=%s AND is_deleted=0 AND JSON_STORAGE_SIZE(binding)<=65536 LIMIT 1""",
                (attempt['provider_receipts'][0]['attempt_id'],))
    binding = db.decode(cur.fetchone()['binding'])
    if (intent.mode != 'design_to_video' or batch.targets != (target,) or batch.owner_id != case['uid']
            or batch.conversation_id != case['cid'] or batch.run_id != rid or batch.route.model != 'sed2'
            or batch.route.ref.route_id != 'ark-video' or batch.route.provider != attempt['quote']['provider']
            or batch.route.price_version != attempt['quote']['price_version']
            or ref['source'] != 'asset' or ref['media_type'] != 'image/jpeg' or ref['kind'] != 'image'
            or any(ref[k] != source[k] for k in ('sha256','size','asset_id'))
            or db.decode(db.encode(execution.binding())) != binding):
        raise RuntimeError('Video order did not consume exactly the reviewed image')
    attempt['reference_sha256'] = ref['sha256']
    attempt['input_sha256'] = execution.input_digest
