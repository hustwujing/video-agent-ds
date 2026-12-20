"""Opt-in owned API journeys. A pending quote is never an authorization."""
import hashlib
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
PROMPT = ('做一个原创玩具短片。先用一张 clarify_choice 单选卡让我确认主角，两个选项标题分别为小青和小橙。'
          '小青是青色金属玩具机器人，小橙是橙色木质玩具机器人。等我选择再立项。'
          '9:16，5 秒单镜头，主角在白色桌面上挥手，无对白、不加音乐。不要搜索或调用沙箱。'
          '选好后建一个 free_create 方案，含一张原创角色定妆图，绑定给唯一镜头。'
          '先发方案剧本确认卡，确认后单独申请这张定妆图的报价。生成后发 design_review 让我选。'
          '每个生成阶段等我点批准，不自动跳过确认。')
PROMPTS = {name:PROMPT + ('选定后停下，不申请视频。' if name == 'design' else
    '选定后用该图申请 paiwo-v7 的一次 5 秒视频报价。' +
    ('拍完再申请整片合片确认，合片交付后停止。' if name == 'delivery' else '视频完成后停止，不合片。'))
    for name in STAGES}


def paid_rows(rows, cid):
    rows('providers', 'SELECT job_id,conversation_id,request_key,media_kind,item_id,task_id,state,'
         "JSON_EXTRACT(receipt,'$.generation_input_ref') AS input_ref FROM provider_attempts "
         'FORCE INDEX(ix_provider_conversation) WHERE conversation_id=%s LIMIT 4', (cid,), 3)
    rows('approvals', 'SELECT id,conversation_id,run_id,phase,status,consumed_job_id,scope FROM approvals '
         'FORCE INDEX(ix_approval_conv) WHERE conversation_id=%s AND is_deleted=0 LIMIT 5', (cid,), 4)
    rows('quotes', "SELECT ref_id,turn_id,JSON_EXTRACT(payload,'$.quote') AS quote FROM conversation_events "
         "FORCE INDEX(ix_event_kind) WHERE conversation_id=%s AND kind='approval.required' AND is_deleted=0 "
         'ORDER BY seq LIMIT 5', (cid,), 4)
    rows('links', "SELECT id,run_id,generation_domain,JSON_UNQUOTE(JSON_EXTRACT(payload,'$.approval_id')) AS approval_id,JSON_EXTRACT(payload,'$.shot_ids') AS targets "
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
    amount = quote.get('estimated_credits')
    require(item.get('id') == target and type(amount) is int and type(item.get('credits')) is int
            and amount == item['credits'] and (amount == 0 if domain == 'post' else amount > 0), 'Invalid quote total')
    model = quote.get('model')
    if domain != 'post':
        require(model and model == scope['generation_settings']['model'], 'Quote model mismatch')
    if domain == 'video':
        require(model == 'paiwo-v7' and item.get('seconds') == 5, 'Unexpected video model or duration')
    return {'approval_id':aid, 'domain':domain, 'phase':approval['phase'], 'target':target,
            'quote_sha256':db.fingerprint(quote), 'scope_sha256':db.fingerprint(scope),
            'model':model, 'credits':amount, 'quote_turn':event['turn_id']}


def approve(flow, stage):
    report = flow.report
    attempts, ceiling = report['attempts'], report['max_credits']
    require(type(ceiling) is int and 1 <= ceiling <= 100000 and len(attempts) < len(STAGES[flow.kind]),
            'Invalid authorization budget or stage')
    require(all(a.get('verified') and a['approval_id'] != stage['approval_id'] for a in attempts)
            and STAGES[flow.kind][len(attempts)] == stage['domain'], 'Previous stage not reconciled or duplicate approval')
    total = sum(a['credits'] for a in attempts) + stage['credits']
    require(type(stage['credits']) is int and total <= ceiling and
            (stage['credits'] == 0 if stage['domain'] == 'post' else stage['credits'] > 0),
            'Cumulative quote over budget or invalid amount')
    attempts.append(stage)
    report['reserved_credits'] = total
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
    require(shot['shot_state'] == 'generate' and shot['duration_sec'] == 5
            and '小青' in json.dumps([design.get('prompt'),state['script_doc']], ensure_ascii=False),
            'Unexpected original character or duration')
    did = design['design_id']
    require(any(r.get('stage_ref') == 'design:' + did for r in shot['ref_images']), 'Design not bound to original shot')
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
    from shared import db, process
    from shared.objects import ObjectStore
    jid = stage['job_id']
    media_type = 'image/' if stage['domain'] == 'image' else 'video/'
    with db.tx() as cur:
        cur.execute('SELECT id,name,media_type,object_ref FROM assets FORCE INDEX(uk_asset_conversation_name) '
                    'WHERE conversation_id=%s AND name LIKE %s AND is_deleted=0 LIMIT 17', (flow.cid, jid[:8] + '-%'))
        rows = cur.fetchall()
    require(len(rows) <= 16, 'Unexpected delivery count')
    asset = exact([r for r in rows if r['media_type'].startswith(media_type)
                   and (not filename or r['name'].endswith('-' + filename[:120]))], 'delivered artifact')
    ref = db.decode(asset['object_ref'])
    require(0 < ref['size'] <= (20 * 1024**2 if media_type == 'image/' else MAX_MEDIA_BYTES), 'Unexpected artifact size')
    with tempfile.TemporaryDirectory(dir=flow.directory) as folder:
        path = Path(folder) / 'original'
        ObjectStore.attachments().get(ref, path)
        require(path.stat().st_size == ref['size'] and digest(path) == ref['sha256'], 'Original artifact changed')
        if media_type == 'image/':
            result = process.run(['ffmpeg','-v','error','-nostdin','-xerror','-threads','1','-i',str(path),
                                  '-map','0:v:0','-frames:v','1','-f','framehash','-'], timeout=30,
                                 output_limit=65536,on_stderr=lambda _:None)
            require(not result.returncode and any(r.startswith(b'0,') for r in result.stdout.splitlines()),
                    'Original image could not be decoded')
            detail = {'sha256':ref['sha256'], 'bytes':ref['size'], 'full_decode':True}
        else:
            detail = media_file(path, 5)
    return {'asset_id':asset['id'], **detail}


def verify_stage(flow, receipts, stage):
    from shared import db, generation_inputs, provider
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
                and take['task_id'] == video['task_id'], 'Assembly does not reference the original shot')
        stage['artifact'] = artifact(flow, stage, Path(output['output_video']).name)
        require(all(stage['artifact'][key] == output[key] for key in ('width','height')), 'Assembly geometry mismatch')
        stage.update(state_sha256=sha, source_job_id=video['job_id'])
        return
    attempt = exact([r for r in receipts['providers'] if r['job_id'] == jid], 'provider request')
    key = provider.request_key(jid,domain,target,'primary')
    require(attempt['request_key'] == key and attempt['state'] == 'completed' and attempt['task_id']
            and attempt['item_id'] == target and attempt['media_kind'] == domain, 'Wrong provider identity')
    state, sha = compiled_state(flow, flow.report['run_id'])
    item = exact(state['design_image_stage' if domain == 'image' else 'video_shots'], 'target')
    take = exact(item.get('takes') or [], 'original take')
    require(take.get('task_id') == attempt['task_id'] and take.get('media_job_id') == jid, 'Wrong committed take')
    ref = db.decode(attempt['input_ref'])
    require(take.get('generation_input_ref') == ref and take.get('estimated_credits') == stage['credits']
            and take.get('model') == stage['model'], 'Committed take lacks original inputs or differs from quote')
    body = generation_inputs.restore(ref, jid, key, domain, target, 'primary', directory=flow.directory)
    require(body['model'] == stage['model'], 'Original input model changed')
    if domain == 'video':
        design = flow.report['attempts'][0]
        images = body['take_input'].get('ref_images', [])
        original = exact([image for image in images if image.get('stage_ref') == 'design:' + design['target']],
                         'approved image in video input')
        require(original.get('uploaded_url') and [original['uploaded_url']] == body['params'].get('ref_images')
                and body['params'].get('duration') == 5 and body['params'].get('generate_type') == 'ref2v',
                'Actual video parameters do not include the approved image')
        params = json.dumps(body['params'], ensure_ascii=False, allow_nan=False).encode()
        stage['params_sha256'] = hashlib.sha256(params).hexdigest()
        from shared.transfers import download
        with tempfile.TemporaryDirectory(dir=flow.directory) as folder:
            path = Path(folder) / 'input'
            download(original['uploaded_url'], path, 20 * 1024**2)
            require(digest(path) == design['artifact']['sha256'], 'Video reference differs from selected design')
            stage['reference_sha256'] = digest(path)
    stage.update(input_sha256=ref['sha256'], task_id=attempt['task_id'], request_key=key, state_sha256=sha)
    stage['artifact'] = artifact(flow, stage, Path(take['local_path']).name)


def execute(flow, snapshot, maximum):
    from run_real_material_shoot import wait_job
    report = flow.report
    report.update(max_credits=maximum, reserved_credits=0, attempts=[], gates=[])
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
        require(type(report['max_credits']) is int and 1 <= report['max_credits'] <= 100000 and
                sum(s['credits'] for s in stages) == report['reserved_credits'] <= report['max_credits'],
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
                    and db.decode(provider['input_ref'])['sha256'] == stage['input_sha256'], 'Original provider mismatch')
            if domain == 'video':
                require(stage['model'] == 'paiwo-v7' and stage['reference_sha256'] == stages[0]['artifact']['sha256'],
                        'Wrong video model or design')
                if receipts['kind'] == 'recovery':
                    restart = stage['restart_intent']
                    require(restart['pending_after_restart'] and restart['job_id'] == jid
                            and all(restart['original'][key] == stage[key] for key in ('request_key','task_id')),
                            'Missing original task after restart')
    except (AssertionError, KeyError, TypeError, ValueError, IndexError, AttributeError):
        issues.add('paid_receipt_or_identity_mismatch')


def bind_stage(job, business, found, call, calls, observations, roles, bindings, missing):
    """Worker attempts can move between services. Check order per log, identity across logs."""
    jid = job['id']
    try:
        require(len(found) == 1, 'Duplicate enqueues')
        events = [r for r in observations if r['identities'].get('job_id') == jid
                  and r['event'].startswith(('cli.', 'job.start', 'job.end', 'job.deferred',
                                             'provider.submit.', 'provider.wait.', 'updream.generate.'))]
        require(all(roles.get(r['source_id']) == 'media' and r['identities'].get('turn_id') == job['turn_id']
                    for r in events), 'Worker role or turn mismatch')
        def rows(event):
            return [r for r in events if r['event'] == event]
        starts, pauses = rows('job.start'), rows('job.deferred')
        require(len(starts) == 1 + len(pauses) and exact(rows('job.end'), 'completion')['status'] == 'completed',
                'Incomplete Media Worker attempts')
        require(len(rows('cli.start')) == len(starts) == len(rows('cli.end')), 'Incomplete CLI lifecycle')
        for source in {r['source_id'] for r in events}:
            commands = [r for r in events if r['source_id'] == source and r['event'] in ('cli.start','cli.end')]
            require([r['event'] for r in commands] == ['cli.start','cli.end'] * (len(commands)//2)
                    and all(r['operation'] == job['kind'].replace('_','-') and
                            (r['event'] == 'cli.start' or r['data'].get('exit_code') == 0) for r in commands),
                    'Wrong CLI path')
        submissions = rows('provider.submit.start') + rows('provider.submit.end')
        waits = rows('provider.wait.start') + rows('provider.wait.end')
        wire = rows('updream.generate.invoked')
        if job['kind'] == 'extract_qc':
            require(not (submissions or waits or wire or pauses) and len(starts) == 1
                    and len([c for c in calls if c['name'] == 'extract_qc']) == 1, 'Unexpected QC activity')
            bindings.append({'job_id': jid, 'call_id': call['id'], 'attempt_count': 1,
                             'observation_refs': [r['sha256'] for r in [*found, *events]]})
            return
        stage = exact([s for s in business['attempts'] if s.get('job_id') == jid], 'verified stage')
        quote = exact([c for c in calls if c['name'] == 'request_approval'
                       and c['turn_id'] == stage['quote_turn']], 'quotation tool')
        decision = exact([r for r in observations if r['event'] == 'approval.decided'
                          and r['identities'].get('approval_id') == stage['approval_id']], 'API decision')
        require(roles.get(decision['source_id']) == 'api' and decision.get('status') == 'approved'
                and decision['identities'].get('origin_turn_id') == stage['quote_turn'],
                'Missing original API approval')
        if stage['domain'] == 'post':
            require(not (submissions or waits or wire), 'Unexpected post generation')
        else:
            accepted = exact(rows('provider.submit.end'), 'provider acceptance')
            require(len(submissions) == 2 and accepted['status'] == 'accepted'
                    and len(rows('provider.wait.start')) == len(rows('provider.wait.end'))
                    and sum(r.get('status') == 'completed' for r in rows('provider.wait.end')) == 1
                    and all(r['identities'].get('request_key') == stage['request_key']
                            for r in submissions + waits + wire)
                    and all(str(r['identities'].get('provider_job_id')) == str(stage['task_id'])
                            for r in [accepted, *waits]), 'Wrong provider request')
            if stage['domain'] == 'video':
                original = exact(wire, 'actual video invocation')
                require(original.get('invocation_state') == 'returned'
                        and original.get('params_sha256') == stage['params_sha256'], 'Different wire parameters')
                if business['case'] == 'live_v6_recovery':
                    require(any(r.get('phase') == 'await_provider' for r in pauses)
                            and len(waits) >= 4, 'Original task never resumed')
            else:
                require(not wire, 'Unexpected video invocation')
        bindings.append({'job_id':jid, 'call_id':call['id'], 'quote_call_id':quote['id'],
                         'approval_id':stage['approval_id'], 'attempt_count':len(starts),
                         'observation_refs':[r['sha256'] for r in [decision, *found, *events]]})
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        missing.add('incomplete_original_generation_path')
