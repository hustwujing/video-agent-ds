"""Additional paid real-machine matrix for normal and recoverable abnormal workflows."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import neutral_paid
from shared import db,media,sandbox_agents
from media_restart_proof import restart_once, snapshot as worker_snapshot
from shared.settings import DATA
from material_shoot_direct import Unsupported, available, template_boundary, original_deliveries, CONTROL

from run_real_material_shoot import select_items,submit,wait_job,require_enabled,complete_seed,seed_parent
from run_real_v3_template_shoots import compile_plan


CONTROL_SCENE = dict(blueprint='free_create', shot_id='shot_01', characters=(),
                     topic='固定镜头，雨后窗边一只蓝色陶瓷花瓶，柔和自然光。')
SINGLE={'blueprint':'bp_seawater_filter_rewrite','variant':'filter_highlight','shot_id':'filter_exec_001',
        'slots':{'Slot_Lead':'char_doubao','Slot_Opening_Prop':'一张星光通行证','Slot_Scene':'未来城市屋顶花园'},
        'topic':'豆包独自启动海水过滤器','aspect_ratio':'16:9','enable_audio':True,'portrait':False,
        'characters':('char_doubao',),'expected_cast':'single'}
TROUBLE={'blueprint':'bp_trouble_maker','variant':'highlight_3shot','shot_id':'shot_05',
         'slots':{'Slot_Lead_A':'char_dafeiyu','Slot_Lead_B':'char_doubao'},
         'topic':'大肥鱼和豆包完成三镜卡点双人舞','aspect_ratio':'16:9','enable_audio':False,'portrait':False,
         'characters':('char_dafeiyu','char_doubao')}
PROVIDER_TIMEOUT=int(os.getenv('XIAOBAI_REAL_PROVIDER_TIMEOUT','2400'))


def start_case(scenario,budget):
    wanted=[('shared','platform'),('shared','shared_assets')]
    control = scenario['blueprint']=='free_create'
    if control:
        offer = available(CONTROL)
        if (budget.report.get('active_case') in ('paid_cancel_after_acceptance','paid_generation_change_mind')
                and offer.route.reconciliation.supports_cancel):
            raise Unsupported('direct_cancel_contract_changed', '当前路线已支持取消，无法验证受理后不支持取消的分支',
                              dict(CONTROL, supports_cancel=False))
    else:
        template_boundary(scenario)
        wanted.append(('blueprint',scenario['blueprint']))
        wanted.extend(('character',character) for character in scenario['characters'])
    items=select_items(tuple(wanted))
    case=budget.create_case(items)
    try:
        plan,manifest=compile_plan(case,scenario)
        if control:
            profile = dict(CONTROL, model=offer.route.model, provider=offer.route.provider)
            fixture = budget.fixture(case)
            fixture.update(profile=profile, prompt_sha256=db.fingerprint(plan['video_shots'][0]['prompt']))
            if 'neutral_targets' in scenario:
                fixture['neutral'] = neutral_paid.preflight(case, plan, manifest, offer, scenario['neutral_targets'])
            budget.save()
    except BaseException:
        budget.cleanup(case);raise
    return case,plan,manifest,wanted


def attempts(jid,budget):
    return budget.provider_rows(jid)


def wait_accepted(jid,budget,timeout=180):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        rows=attempts(jid,budget)
        if any(row['state']=='completed' for row in rows):
            raise ValueError('Original task already completed before cancellation')
        if len(rows)==1 and rows[0]['state']=='accepted' and rows[0]['task_id']:return rows
        time.sleep(1)
    raise TimeoutError('Provider did not accept the paid canary')


def probe_assets(case,jid,minimum,*,budget,result):
    selected = original_deliveries(budget, case, jid, result['result'])
    if len(selected) != minimum:
        raise ValueError('Unexpected number of original video deliveries')
    ffprobe=shutil.which('ffprobe')
    if not ffprobe:raise RuntimeError('ffprobe is required')
    evidence=[]
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder:
        for index,(asset,receipt) in enumerate(selected):
            from legacy_paid_budget import download_video
            target=Path(folder)/f'{index}.mp4';content=download_video(db.decode(asset['object_ref']),target,budget=budget)
            run=subprocess.run([ffprobe,'-v','error','-select_streams','v:0','-count_packets','-show_entries',
                'stream=width,height,nb_read_packets:format=duration','-of','json',str(target)],capture_output=True,text=True,timeout=30,check=True)
            info=json.loads(run.stdout);stream=(info.get('streams') or [{}])[0];duration=float((info.get('format') or {}).get('duration') or 0)
            if duration<=0 or int(stream.get('nb_read_packets') or 0)<=0:raise RuntimeError('Paid result is not playable')
            if budget.fixture(case).get('profile') and (
                    abs(duration - CONTROL['duration_sec']) > 0.5
                    or (int(stream['width']),int(stream['height'])) != (864,496)):
                raise RuntimeError('Unexpected direct control duration or frame size')
            evidence.append({**receipt,'asset_id':asset['id'],'content':content,'duration_sec':duration,'width':int(stream['width']),
                             'height':int(stream['height']),'packets':int(stream['nb_read_packets'])})
    return evidence


def normal(selector,scenario,shots=None,replay=False,*,budget):
    case=None
    try:
        case,plan,manifest,_=start_case(scenario,budget);selected=shots or [scenario['shot_id']]
        jid=submit(case,plan,manifest,selected,replay=replay,budget=budget);result=wait_job(jid,PROVIDER_TIMEOUT)
        if result['status']!='completed':
            if selector in neutral_paid.SCOPES:
                raise RuntimeError('Original neutral order was not fully delivered; reconcile the original job')
            raise RuntimeError('Paid workflow failed: '+json.dumps(result['result'],ensure_ascii=False)[:1000])
        videos=probe_assets(case,jid,len(selected),budget=budget,result=result);rows=attempts(jid,budget)
        if replay and len(rows)!=1:raise RuntimeError('Duplicate confirmation created multiple provider attempts')
        budget.settle(jid,result['status'],rows=rows)
        return {'case':selector,'passed':True,'job_id':jid,'provider_tasks':[r['task_id'] for r in rows],'videos':videos}
    finally:budget.cleanup(case)


def neutral_control(selector, budget):
    orders = []
    for targets in neutral_paid.SCOPES[selector]:
        scenario = dict(CONTROL_SCENE, shot_id=targets[0], neutral_targets=targets)
        try:
            order = normal(selector, scenario, list(targets), budget=budget)
        except Unsupported as error:
            if orders:
                # A later preflight failure must not erase earlier charges and requests.
                raise RuntimeError('Neutral control stopped after a settled order') from error
            raise
        orders.append(order)
    return dict(case=selector, passed=True, jobs=[row['job_id'] for row in orders],
                provider_tasks=[task for row in orders for task in row['provider_tasks']],
                videos=[video for row in orders for video in row['videos']])


def trouble_batch(budget):
    case=None
    try:
        case,plan,manifest,_=start_case(TROUBLE,budget);selected=['shot_01','shot_05','shot_10']
        jid=submit(case,plan,manifest,selected,budget=budget);result=wait_job(jid,PROVIDER_TIMEOUT);rows=attempts(jid,budget)
        if result['status']=='completed':
            videos=probe_assets(case,jid,3,budget=budget,result=result)
            budget.settle(jid,result['status'],rows=rows)
            return {'case':'paid_v3_trouble_batch','passed':True,'job_id':jid,'outcome':'all_completed',
                    'provider_tasks':[row['task_id'] for row in rows],'videos':videos}
        raise RuntimeError('The original three-shot direct order did not deliver every shot')
    finally:budget.cleanup(case)


def trouble_sequential(budget):
    results=[]
    for shot in ('shot_01','shot_05','shot_10'):
        results.append(normal('paid_v3_trouble_sequential_'+shot,TROUBLE,[shot],budget=budget))
    return {'case':'paid_v3_trouble_sequential','passed':True,
            'jobs':[row['job_id'] for row in results],
            'provider_tasks':[task for row in results for task in row['provider_tasks']],
            'videos':[video for row in results for video in row['videos']]}


def cancelled(budget):
    case = None
    try:
        case,plan,manifest,_ = start_case(CONTROL_SCENE,budget)
        jid = submit(case,plan,manifest,CONTROL_SCENE['shot_id'],budget=budget)
        accepted, = wait_accepted(jid,budget)
        attempt = budget.attempt(jid)
        attempt['accepted_request'] = dict(accepted)
        budget.record_cancel(jid)

        def cancel():
            with db.tx() as cur:
                return media.cancel(cur,case['cid'],jid)

        if budget.audit:
            ids = dict(conversation_id=case['cid'], turn_id=case['tid'], request_id=budget.audit.run_id)
            status = budget.audit.call(ids,'media.cancel',cancel,lambda value: dict(
                result_category='cancellation_requested', result_count=int(value=='cancelling')))
        else:
            status = cancel()
        if status != 'cancelling':
            raise RuntimeError('Original accepted job did not receive the cancellation request')
        result = wait_job(jid,PROVIDER_TIMEOUT)
        if (result['status'] != 'completed' or '无法取消' not in result['result'].get('message','')
                or result['result'].get('released') != []):
            raise RuntimeError('Expected a cannot-cancel notice and complete original paid delivery')
        attempt['cancel_outcome'] = 'cannot_cancel'
        videos = probe_assets(case,jid,1,budget=budget,result=result)
        budget.settle(jid,result['status'])
        return dict(case='paid_cancel_after_acceptance',passed=True,job_id=jid,
                    provider_task=accepted['task_id'],cancel_outcome='cannot_cancel',videos=videos)
    finally:
        budget.cleanup(case)


def restarted(budget):
    case=None
    try:
        case,plan,manifest,_=start_case(CONTROL_SCENE,budget);jid=submit(case,plan,manifest,CONTROL_SCENE['shot_id'],budget=budget)
        original = restart_once(case['cid'], jid, budget.attempt(jid), budget.save)
        result=wait_job(jid,PROVIDER_TIMEOUT);final=attempts(jid,budget)
        if (result['status'] != 'completed' or len(final) != 1 or final[0]['state'] != 'completed'
                or any(final[0][key] != original[key] for key in ('request_key','task_id'))):
            raise RuntimeError('Worker restart replayed or lost the provider task')
        videos=probe_assets(case,jid,1,budget=budget,result=result)
        budget.settle(jid,result['status'],rows=final)
        return {'case':'paid_restart_after_acceptance','passed':True,'job_id':jid,'provider_task':original['task_id'],'videos':videos}
    finally:budget.cleanup(case)


def generation_changed(budget):
    original = cancelled(budget)
    changed = dict(CONTROL_SCENE,topic='固定镜头，黄昏木桌上一把黄色茶壶，暖色自然光。')
    replacement = normal('paid_generation_change_mind_replacement',changed,budget=budget)
    return dict(case='paid_generation_change_mind',passed=True,
                original_job_id=original['job_id'],original_provider_task=original['provider_task'],
                cancel_outcome=original['cancel_outcome'],replacement_job_id=replacement['job_id'],
                replacement_provider_tasks=replacement['provider_tasks'],videos=original['videos']+replacement['videos'])


def wait_sandbox(jid,timeout=240):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute('SELECT status,phase,sandbox_id FROM media_jobs WHERE id=%s AND is_deleted=0',(jid,));row=cur.fetchone()
        if row and row['status']=='running' and row['sandbox_id']:return row
        time.sleep(1)
    raise TimeoutError('Sandbox edit did not start')


def allocation_rows(cur,jid):
    cur.execute('SELECT id,attempt_no,state FROM sandbox_allocation_attempts FORCE INDEX (uk_allocation_attempt) '
                'WHERE job_id=%s ORDER BY attempt_no LIMIT 65',(jid,))
    rows=cur.fetchall()
    if len(rows)>64:raise RuntimeError('Original job allocation count exceeds 64')
    return rows


def update_original_sandbox(cur,case,follow,jid):
    from shared.errors import Cancelled
    seed_parent(cur,case)
    cur.execute("SELECT id FROM turns FORCE INDEX (uk_turn_id) WHERE id=%s AND conversation_id=%s "
                "AND owner_id=%s AND status='completed' AND cancel_requested IS NULL AND is_deleted=0 FOR UPDATE",
                (case['tid'],case['cid'],case['uid']))
    if not cur.fetchone():raise Cancelled()
    cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status,root_turn_id,root_queued_at) "
                "VALUES(%s,%s,%s,%s,'user',%s,'running',%s,UNIX_TIMESTAMP(NOW(6))*1000)",
                (follow,case['cid'],case['uid'],follow,db.encode({'text':'改变想法：不要第一版，改成第二版文字方案'}),follow))
    reply=sandbox_agents.update(cur,case['cid'],follow,jid,'改变想法：停止原来的表述，用 edit_kit.finish_task 完成任务，summary 仅填“第二版剪辑计划已完成”。',[],extra={'result_mode':'text','input_refs':[]})
    if reply['status']!='accepted':raise RuntimeError('Mid-edit update was not accepted')
    cur.execute("UPDATE turns FORCE INDEX (uk_turn_id) SET status='completed' WHERE id=%s AND conversation_id=%s "
                "AND owner_id=%s AND status='running' AND cancel_requested IS NULL AND is_deleted=0",
                (follow,case['cid'],case['uid']))
    if cur.rowcount!=1:raise Cancelled()
    return reply


def wait_sandbox_cleanup(jid,timeout=300):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute('SELECT phase,sandbox_id FROM media_jobs WHERE id=%s AND is_deleted=0',(jid,));row=cur.fetchone()
            active=any(item['state']!='retired' for item in allocation_rows(cur,jid))
        if row and row['phase']=='done' and not active:return
        time.sleep(2)
    raise TimeoutError('Sandbox cleanup did not finish')


def sandbox_case(selector,*,restart=False,update=False,budget):
    case=None
    try:
        items=select_items((('shared','platform'),('shared','shared_assets')));case=budget.create_case(items)
        spec={'protocol_version':2,'title':'中途控制真机剪辑','instruction':'先使用 shell 执行 sleep 45，再用 edit_kit.finish_task 完成任务，summary 仅填“第一版剪辑计划已完成”。',
              'input_mode':'none','input_refs':[],'result_mode':'text','expected_artifacts':[],'harness':'deepseek'}
        attempt=budget.begin_sandbox(case,spec)
        def dispatch():
            return media.submit(case['cid'],case['lease'],case['tid'],'agent_edit','',spec)
        result=budget.audit.submit(case,'media.submit',dispatch) if budget.audit else dispatch()
        jid=result['job_id']
        budget.submitted(attempt,result)
        complete_seed(case)
        started=wait_sandbox(jid);revision=None
        attempt['sandbox_id']=started['sandbox_id'];budget.save()
        if budget.audit:
            attempt['active_tool']=budget.audit.running_tool(case,jid)
            budget.save()
        if update:
            follow=db.ident()
            attempt['update_intent']={'turn_id':follow,'job_id':jid,'original_owner':{key:case[key] for key in ('cid','uid','tid','lease')},'instruction_sha256':db.fingerprint('改变想法：停止原来的表述，用 edit_kit.finish_task 完成任务，summary 仅填“第二版剪辑计划已完成”。'),'input_refs':[],'result_mode':'text'}
            budget.save()
            with db.tx() as cur:
                reply=update_original_sandbox(cur,case,follow,jid)
            revision=reply['revision'];attempt['accepted_revision']=revision;budget.save()
        if restart:
            restart_once(case['cid'], jid, attempt, budget.save, sandbox_id=started['sandbox_id'])
        final=wait_job(jid,PROVIDER_TIMEOUT)
        if final['status']!='completed':raise RuntimeError('Sandbox edit did not recover: '+json.dumps(final['result'],ensure_ascii=False)[:1000])
        wait_sandbox_cleanup(jid)
        with db.tx() as cur:
            cur.execute('SELECT revision,execution_revision FROM sandbox_agent_jobs WHERE job_id=%s',(jid,));revisions=cur.fetchone()
            allocations=len(allocation_rows(cur,jid))
        if update and revisions['execution_revision']!=revisions['revision']:raise RuntimeError('Updated edit revision was not executed')
        budget.settle_sandbox(jid,revisions)
        task=(final.get('result') or {}).get('task_result') or {}
        expected='第二版剪辑计划已完成' if update else '第一版剪辑计划已完成'
        text_verified=task.get('status')=='completed' and expected==(task.get('summary') or '').strip().rstrip('。')
        if budget.audit:
            budget.audit.save_snapshot(case['cid'])
            if not text_verified:
                raise ValueError('Missing expected original text delivery for this revision')
        return {'case':selector,'passed':True,'job_id':jid,'sandbox_id':started['sandbox_id'],'updates':revisions,
                'allocation_attempts':allocations,'requested_revision':revision,'text_verified':text_verified}
    finally:budget.cleanup(case)



def invocation_seconds(selector,timeout):
    if selector in ('paid_v3_trouble_sequential', neutral_paid.SEQUENTIAL):return 3*(timeout+1200)
    if selector=='paid_generation_change_mind':return 2*(timeout+1200)
    if selector in {neutral_paid.BATCH,'paid_v3_trouble_batch','paid_restart_after_acceptance','paid_edit_restart_mid_execution'}:
        return timeout+2400
    return timeout+1800

def main():
    from legacy_paid_budget import PaidInvocation,credit_limit,bounded_timeout,total_timeout
    global PROVIDER_TIMEOUT
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path)
    parser.add_argument('--max-credits',type=credit_limit,required=True)
    parser.add_argument('--total-timeout',type=total_timeout)
    parser.add_argument('--process-log',action='append',type=Path,default=[])
    parser.add_argument('--timeout',type=bounded_timeout,default=os.getenv('XIAOBAI_REAL_PROVIDER_TIMEOUT','2400'))
    parser.add_argument('--allow-service-restart',action='store_true',help='Only in the separately authorized exclusive restart window')
    parser.add_argument('--case',action='append',default=[]);args=parser.parse_args();require_enabled()
    cases=(
        ('paid_v3_seawater_single',lambda:normal('paid_v3_seawater_single',SINGLE,budget=budget)),
        ('paid_v3_trouble_batch',lambda:trouble_batch(budget)),
        ('paid_v3_trouble_sequential',lambda:trouble_sequential(budget)),
        ('paid_duplicate_confirmation',lambda:normal('paid_duplicate_confirmation',CONTROL_SCENE,replay=True,budget=budget)),
        ('paid_cancel_after_acceptance',lambda:cancelled(budget)),
        ('paid_restart_after_acceptance',lambda:restarted(budget)),
        ('paid_generation_change_mind',lambda:generation_changed(budget)),
        ('paid_edit_restart_mid_execution',lambda:sandbox_case('paid_edit_restart_mid_execution',restart=True,budget=budget)),
        ('paid_edit_change_mind',lambda:sandbox_case('paid_edit_change_mind',update=True,budget=budget)),
    )
    if any(selector in neutral_paid.SCOPES for selector in args.case):
        neutral_paid.require_selection(args.case, args.max_credits, args.process_log)
        cases = ((args.case[0], lambda:neutral_control(args.case[0], budget)),)
    if args.case:
        unknown=set(args.case)-{selector for selector,_ in cases}
        if unknown:raise ValueError('Unknown paid case selector: '+repr(sorted(unknown)))
        cases=tuple(item for item in cases if item[0] in set(args.case))
    if any(name in {'paid_restart_after_acceptance','paid_edit_restart_mid_execution'} for name,_ in cases) and not args.allow_service_restart:
        raise ValueError('Selected cases require an explicit exclusive service restart window')
    if any(name in {'paid_restart_after_acceptance','paid_edit_restart_mid_execution'} for name,_ in cases):
        if any(name == 'paid_restart_after_acceptance' for name,_ in cases) and not args.process_log:
            raise ValueError('Restart verification requires the actual media process log')
        worker_snapshot()
    PROVIDER_TIMEOUT=args.timeout
    budget=PaidInvocation(args.output,args.max_credits)
    try:
        with budget.deadline(args.total_timeout or sum(invocation_seconds(name,args.timeout) for name,_ in cases)):
            for selector,run in cases:
                from legacy_shoot_capture import run_verified
                budget.report['active_case'] = selector
                if selector.startswith('paid_v3_'):
                    template_boundary(SINGLE if selector=='paid_v3_seawater_single' else TROUBLE)
                run_verified(budget,selector,args.process_log,run)
            budget.finish()
    except Unsupported as error:
        budget.failure(error)
        raise SystemExit(1) from None
    except BaseException as error:
        budget.failure(error);raise


if __name__=='__main__':main()
