"""Consume one leased direct job step. SQL and file operations stay off the I/O loop."""
import logging
import time

from shared import (agent_settings, credit_ledger, db, direct_execution, direct_snapshot,
                    generation_scope, materials, media, media_errors, media_queue, telemetry)
from shared.direct_local import CapacityBusy, run_sql
from shared.direct_takes import asset_id as _asset_id
from shared.errors import Failure, OperationError
from shared.error_diagnostics import exception_details, report
from shared.media_routes import RouteChoice
from shared.runtime_config import value
from direct_generation import advance_original
import direct_publication as publication


def _batch(job, args):
    batch = direct_snapshot.batch_manifest(args['_direct_snapshot'],expected_quote_digest=args['quote_digest'])
    if (args['_direct_order'] != 'direct.' + args['approval_id'] or batch.targets != tuple(args['shot_ids'])
            or (job['owner_id'],job['conversation_id'],job['run_id'],job['generation_domain']) !=
               (batch.owner_id,batch.conversation_id,batch.run_id,batch.domain)):
        raise credit_ledger.LedgerError()
    return batch


def _execution(job, args, batch, target):
    return batch.execution(target, approval_id=args['approval_id'], job_id=job['id'],
                           order_key=args['_direct_order'], lease=job['lease'])


def _authority(cur, execution):
    # Called only on fresh intent, after direct_execution locked the original parent and approval.
    e = execution
    cur.execute('SELECT run_id,scope FROM approvals WHERE id=%s AND conversation_id=%s '
                'AND consumed_job_id=%s AND is_deleted=0',(e.approved.approval_id,e.conversation_id,e.job_id))
    original = cur.fetchone()
    scope = db.decode(original['scope'])
    generation_scope.require_current(cur,e.conversation_id,original['run_id'],scope)
    role = e.route.adapter.role
    settings = agent_settings.resolve(cur,dict(id=e.conversation_id,owner_id=e.owner_id),role)
    if settings != scope.get('generation_settings') or settings['model'] != e.route.model:
        raise OperationError(Failure('generation_reconfirmation_required','生成方案已变更','authorization',
                                     '请按新方案重新确认'))
    return RouteChoice(role=role,selection_revision=settings['selection_revision'],explicit=e.route.ref),e.approved.quote


def _asset(cur, execution, ref, mime):
    ext = {'image/png':'png','image/jpeg':'jpg','video/mp4':'mp4'}[mime]
    aid = _asset_id(execution.job_id, execution.target)
    name = f'{aid}-{execution.target}.{ext}'
    cur.execute('INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES (%s,%s,%s,%s,%s)',
                (aid, execution.conversation_id, name, mime, db.encode(ref)))
    from contextlib import nullcontext
    media.progress(dict(id=execution.job_id, lease=execution.lease, conversation_id=execution.conversation_id),
                   'publishing',item_id=execution.target,message='已交付并完成结算',transaction=lambda:nullcontext(cur))


def _finalize(cur, execution, receipt, ref, content_type=None):
    if ref is not None:
        if not receipt.can_publish:
            raise credit_ledger.LedgerError()
        _asset(cur,execution,ref,content_type)


def _rows(cur, job, args):
    cur.execute("""SELECT target,state,decision_key FROM credit_order_items FORCE INDEX(uk_credit_target)
                   WHERE owner_id=%s AND order_key=%s AND is_deleted=0 ORDER BY target LIMIT %s""",
                (job['owner_id'],args['_direct_order'],credit_ledger.MAX_ITEMS+1))
    items = list(cur.fetchall())
    if not items or [i['target'] for i in items] != args['shot_ids']:
        raise credit_ledger.LedgerError()
    return items


def _asset_rows(cur, job, settled):
    if not settled:
        return {}
    ids = [_asset_id(job['id'], target) for target in settled]
    marks = ','.join(['%s']*len(ids))
    cur.execute(f"""SELECT id,name,media_type,object_ref FROM assets FORCE INDEX(uk_asset_id)
                    WHERE conversation_id=%s AND is_deleted=0 AND JSON_STORAGE_SIZE(object_ref)<=16384
                    AND id IN ({marks}) LIMIT %s""", (job['conversation_id'],*ids,len(ids)))
    rows = {row['id']:row for row in cur.fetchall()}
    if set(rows) != set(ids):
        raise credit_ledger.LedgerError()
    return {target:dict(rows[aid],object_ref=db.decode(rows[aid]['object_ref']))
            for target,aid in zip(settled,ids,strict=True)}


def _failure(cur, job, args, batch, released, releases):
    # Preserve the raw bounded incident for the authorized agent only.
    marks = ','.join(['%s'] * len(released))
    cur.execute(f"""SELECT target,attempt_id,diagnostics FROM direct_execution_bindings
                   WHERE job_id=%s AND target IN ({marks}) AND is_deleted=0
                   AND JSON_EXTRACT(diagnostics,'$.latest') IS NOT NULL
                   ORDER BY target LIMIT 1""",(job['id'],*released))
    row = cur.fetchone()
    if row and row['target'] in released and 'latest' in db.decode(row['diagnostics']):
        e = _execution(job,args,batch,row['target'])
        scope = direct_execution._scope(e,row['attempt_id'])
        incident = media_errors.restore(db.decode(row['diagnostics'])['latest'],scope)
        if incident.outcome in ('rejected','failed'):
            public = incident.public()
            public['message'] += '，未交付项已解冻'
            return public, incident.for_agent(scope)['untrusted_diagnostic']
        diagnostic = incident.for_agent(scope)['untrusted_diagnostic']
    else:
        diagnostic = None
    for release in releases:
        target = release['target']
        code, _, request = release['evidence'].partition('.')
        if (release['reason'] != 'undeliverable' or not code.startswith('direct_input_')
                or target not in released or request != direct_execution.request_key(job['id'],target)):
            continue
        if diagnostic is None:
            diagnostic = dict(phase='input_validation',code=code,target=target)
        failure = Failure('direct_input_unavailable','参考素材无法使用，未交付项已解冻',
                          'input_validation','请重新选择当前对话中的原件并确认生成方案')
        return failure.public(job['id']), diagnostic
    failure = Failure('direct_delivery_unavailable','部分生成结果未能交付，未交付项已解冻',
                      'delivery','请查看原任务的交付与积分记录，避免重复提交',False,'unknown')
    return failure.public(job['id']), diagnostic


def _finish(cur, job, args, batch, items, delivered, plan):
    settled = [i['target'] for i in items if i['state']=='settled']
    released = [i['target'] for i in items if i['state']=='released']
    if len(settled) + len(released) != len(items):
        raise credit_ledger.LedgerError()
    assets = [dict(id=a['id'], name=a['name'], media_type=a['media_type'],
                   url=f"./api/conversations/{job['conversation_id']}/assets/{a['id']}") for a in delivered.values()]
    status = 'completed'
    diagnostic = None
    result = dict(message='生成结果已交付',delivered=settled,released=released,phase=args['phase'])
    field, key = ('design_results','design_id') if batch.domain == 'image' else ('video_results','shot_id')
    result[field] = [{key:i['target'], 'status':'completed', 'asset_id':delivered[i['target']]['id']}
                     if i['state']=='settled' else {key:i['target'], 'status':'failed'} for i in items]
    if released:
        keys = [i['decision_key'] for i in items if i['state']=='released']
        marks = ','.join(['%s']*len(keys))
        cur.execute(f"""SELECT target,reason,evidence FROM credit_transactions WHERE owner_id=%s AND order_key=%s
                        AND op_key IN ({marks}) AND kind='release' AND is_deleted=0 ORDER BY target LIMIT %s""",
                    (job['owner_id'],args['_direct_order'],*keys,len(keys)+1))
        releases = cur.fetchall()
        reasons = [r['reason'] for r in releases]
        if len(reasons) != len(released):
            raise credit_ledger.LedgerError()
        if job['cancel_requested'] and all(r in ('cancelled_before_send','provider_cancelled') for r in reasons):
            status = 'cancelled'
            for item in result[field]:
                if item[key] in released:
                    item['status'] = 'cancelled'
            result['message'] = '已停止生成，已交付的结果保留，未交付项已解冻'
        else:
            status = 'failed'
            result['error'],diagnostic = _failure(cur,job,args,batch,released,releases)
            result['message'] = result['error']['message']
    elif job['cancel_requested']:
        result['message'] = '已受理的生成无法取消，结果已交付并按实际交付结算'
    if isinstance(plan, publication.Unavailable):
        result['plan_update'] = 'unavailable'
        result['message'] += '。已交付的文件保存在对话附件中，未能同步到拍摄方案，请勿重复生成'
        telemetry.event('media.direct.plan_unavailable', job_id=job['id'], error_code=plan.code)
        if diagnostic is None:
            diagnostic = dict(phase='plan_update',code=plan.code)
    elif plan == 'attached':
        result['plan_update'] = plan
    cur.execute("""UPDATE media_jobs SET status=%s,phase='done',result=%s,lease=NULL,lease_until=NULL,
                   finished_at=NOW(6) WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND is_deleted=0""",
                (status,db.encode(result),job['id'],job['lease']))
    if cur.rowcount != 1:
        raise db.LeaseLost()
    media_queue.finish(cur,job)
    media.publish(cur,job,status,result,assets,provider_diagnostic=diagnostic)
    materials.release(cur,'media',job['id'])
    return status


def _select(job, args, batch, *, after=None, delay=None, prepared=None):
    with db.tx() as cur:
        cur.execute('SELECT id FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0 FOR UPDATE',
                    (job['conversation_id'],job['owner_id']))
        if not cur.fetchone():
            raise db.LeaseLost()
        row = media.owned(cur,job,lock=True)
        items = _rows(cur,row,args)
        pending = [i['target'] for i in items if i['state']=='frozen']
        if not pending:
            delivered = _asset_rows(cur,row,[i['target'] for i in items if i['state']=='settled'])
            plan = None
            if delivered:
                source = publication.capture(cur,row,args,delivered)
                if prepared is None and isinstance(source, publication.Source):
                    return source
                plan = publication.commit(cur,row,source,prepared)
                if plan == 'waiting':
                    return None
            status = _finish(cur,row,args,batch,items,delivered,plan)
            telemetry.event('media.direct.finishing',job_id=job['id'],status=status)
            return None
        if after is None:
            cursor = args.get('_direct_cursor','')
            return next((t for t in pending if t>cursor),pending[0])
        cur.execute("""UPDATE media_jobs SET payload=JSON_SET(payload,'$._direct_cursor',%s)
                       WHERE id=%s AND lease=%s AND is_deleted=0""",(after,job['id'],job['lease']))
        media.pause_owned(cur,row,delay,'await_provider')


def _start(job):
    media.started(job)
    if job.get('recovering'):
        media.progress(job,'recovering')
    args = db.decode(job['payload'])
    batch = _batch(job,args)
    return args,batch,_select(job,args,batch)


async def _publish(job, args, batch, source, runtime):
    prepared = await publication.prepare(job, source, runtime)
    await run_sql(_select, job, args, batch, prepared=prepared)


async def _step(job, runtime):
    args,batch,target = await run_sql(_start,job)
    if target is None:
        return
    if isinstance(target, publication.Source):
        return await _publish(job, args, batch, target, runtime)
    e = _execution(job,args,batch,target)
    delay = value('GENERATION_POLL_SECONDS')
    if runtime is None or runtime.routes.get(e.route.ref) != e.route:
        raise OperationError(Failure('direct_route_unavailable','生成通道暂不可用','authorization'))
    deadline = time.monotonic() + value('TRANSFER_SECONDS')
    try:
        step = await advance_original(e,args['_direct_snapshot'],authority=_authority,finalize=_finalize,
                                      **runtime.resources(e.route,deadline=deadline))
    except (OperationError, CapacityBusy) as exc:
        if isinstance(exc,OperationError) and exc.failure.code != 'direct_capacity':
            raise
        await run_sql(media.progress,job,'provider_capacity_wait',item_id=target)
    else:
        if step.receipt and step.receipt.reason == 'cannot_cancel':
            await run_sql(media.progress,job,'provider_waiting',item_id=target,
                            message='供应商已受理，无法取消。生成将继续，按交付结果结算',cancel_notice=True)
        if ((step.receipt and step.receipt.posted)
                or (step.attempt and (step.attempt.state in ('failed','rejected','cancelled')
                    or (step.attempt.state=='completed' and step.attempt.result_ref)))):
            delay = 0
    source = await run_sql(_select,job,args,batch,after=target,delay=delay)
    if isinstance(source, publication.Source):
        await _publish(job, args, batch, source, runtime)


async def execute(job,runtime):
    from direct_loop import keep_lease
    with telemetry.bind(trace_id=job.get('trace_id') or job['id'],conversation_id=job['conversation_id'],
                        job_id=job['id'],turn_id=job['turn_id']):
        try:
            async with keep_lease(job):
                await _step(job,runtime)
        except db.LeaseLost:
            telemetry.event('media.direct.lease_lost',job_id=job['id'])
        except Exception as exc:
            report('media.direct.step_failed',level=logging.ERROR,error_type=type(exc).__name__,
                   error_code=exc.failure.code if isinstance(exc,OperationError) else 'direct_step_failed',
                   **exception_details(exc))
            try:
                await run_sql(media.pause,job,value('MEDIA_RETRY_SECONDS'),'await_provider')
            except db.LeaseLost:
                pass
