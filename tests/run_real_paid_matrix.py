"""Additional paid real-machine matrix for normal and recoverable abnormal workflows."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from shared import db,media,materials,sandbox_agents
from shared.objects import ObjectStore
from shared.settings import DATA

from run_real_material_shoot import create_case,select_items,submit,wait_job,cleanup,require_enabled
from run_real_v3_template_shoots import compile_plan


GESTURE={'blueprint':'bp_gesture_control_dance','variant':'gesture_7s','shot_id':'shot_01',
         'slots':{'Slot_Dancer':'char_genshin_hutao'},'topic':'胡桃在城市天台跟随前景手势跳舞',
         'aspect_ratio':'9:16','enable_audio':False,'portrait':True,'characters':('char_genshin_hutao',)}
SINGLE={'blueprint':'bp_seawater_filter_rewrite','variant':'filter_highlight','shot_id':'filter_exec_001',
        'slots':{'Slot_Lead':'char_doubao','Slot_Opening_Prop':'一张星光通行证','Slot_Scene':'未来城市屋顶花园'},
        'topic':'豆包独自启动海水过滤器','aspect_ratio':'16:9','enable_audio':True,'portrait':False,
        'characters':('char_doubao',),'expected_cast':'single'}
TROUBLE={'blueprint':'bp_trouble_maker','variant':'highlight_3shot','shot_id':'shot_05',
         'slots':{'Slot_Lead_A':'char_genshin_hutao','Slot_Lead_B':'char_doubao'},
         'topic':'胡桃和豆包完成三镜卡点双人舞','aspect_ratio':'16:9','enable_audio':False,'portrait':False,
         'characters':('char_genshin_hutao','char_doubao')}
PROVIDER_TIMEOUT=int(os.getenv('XIAOBAI_REAL_PROVIDER_TIMEOUT','2400'))


def start_case(scenario):
    wanted=[('shared','platform'),('shared','shared_assets'),('blueprint',scenario['blueprint'])]
    wanted.extend(('character',character) for character in scenario['characters'])
    items=select_items(tuple(wanted));case=create_case(items)
    try:plan,manifest=compile_plan(case,scenario)
    except BaseException:
        cleanup(case);raise
    return case,plan,manifest,wanted


def attempts(jid):
    with db.tx() as cur:
        cur.execute('SELECT state,task_id,error_code FROM provider_attempts WHERE job_id=%s AND is_deleted=0 ORDER BY pk_id',(jid,))
        return cur.fetchall()


def wait_accepted(jid,timeout=180):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        rows=attempts(jid)
        if any(row['state'] in {'accepted','completed'} and row['task_id'] for row in rows):return rows
        time.sleep(1)
    raise TimeoutError('Provider did not accept the paid canary')


def probe_assets(case,jid,minimum):
    with db.tx() as cur:
        cur.execute("SELECT id,name,object_ref FROM assets WHERE conversation_id=%s AND name LIKE %s AND media_type LIKE 'video/%%' AND is_deleted=0 ORDER BY pk_id",
                    (case['cid'],jid[:8]+'-%'));assets=cur.fetchall()
    if len(assets)<minimum:raise RuntimeError(f'Expected {minimum} playable videos, got {len(assets)}')
    ffprobe=shutil.which('ffprobe')
    if not ffprobe:raise RuntimeError('ffprobe is required')
    evidence=[]
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder:
        for index,asset in enumerate(assets):
            target=Path(folder)/f'{index}.mp4';ObjectStore().get(db.decode(asset['object_ref']),target)
            run=subprocess.run([ffprobe,'-v','error','-select_streams','v:0','-count_packets','-show_entries',
                'stream=width,height,nb_read_packets:format=duration','-of','json',str(target)],capture_output=True,text=True,timeout=30,check=True)
            info=json.loads(run.stdout);stream=(info.get('streams') or [{}])[0];duration=float((info.get('format') or {}).get('duration') or 0)
            if duration<=0 or int(stream.get('nb_read_packets') or 0)<=0:raise RuntimeError('Paid result is not playable')
            evidence.append({'asset_id':asset['id'],'duration_sec':duration,'width':int(stream['width']),
                             'height':int(stream['height']),'packets':int(stream['nb_read_packets'])})
    return evidence


def normal(selector,scenario,shots=None,replay=False):
    case=None
    try:
        case,plan,manifest,_=start_case(scenario);selected=shots or [scenario['shot_id']]
        jid=submit(case,plan,manifest,selected,replay=replay);result=wait_job(jid,PROVIDER_TIMEOUT)
        if result['status']!='completed':raise RuntimeError('Paid workflow failed: '+json.dumps(result['result'],ensure_ascii=False)[:1000])
        videos=probe_assets(case,jid,len(selected));rows=attempts(jid)
        if replay and len(rows)!=1:raise RuntimeError('Duplicate confirmation created multiple provider attempts')
        return {'case':selector,'passed':True,'job_id':jid,'provider_tasks':[r['task_id'] for r in rows],'videos':videos}
    finally:cleanup(case)


def trouble_batch():
    case=None
    try:
        case,plan,manifest,_=start_case(TROUBLE);selected=['shot_01','shot_05','shot_10']
        jid=submit(case,plan,manifest,selected);result=wait_job(jid,PROVIDER_TIMEOUT);rows=attempts(jid)
        if result['status']=='completed':
            videos=probe_assets(case,jid,3)
            return {'case':'paid_v3_trouble_batch','passed':True,'job_id':jid,'outcome':'all_completed',
                    'provider_tasks':[row['task_id'] for row in rows],'videos':videos}
        code=((result.get('result') or {}).get('error') or {}).get('code')
        completed=[row for row in rows if row['state']=='completed' and row['task_id']]
        rejected=[row for row in rows if row['state']=='rejected' and row['error_code']=='INSUFFICIENT_CREDIT' and not row['task_id']]
        if code!='insufficient_credit' or not completed or not rejected or len(rows)!=len(selected):
            raise RuntimeError('Trouble batch failed outside the bounded credit-exhaustion contract: '+json.dumps(result,ensure_ascii=False)[:1200])
        videos=probe_assets(case,jid,len(completed))
        return {'case':'paid_v3_trouble_batch','passed':True,'job_id':jid,'outcome':'credit_exhaustion_preserved_partial_results',
                'completed_provider_tasks':[row['task_id'] for row in completed],'rejected_without_task':len(rejected),'videos':videos}
    finally:cleanup(case)


def trouble_sequential():
    results=[]
    for shot in ('shot_01','shot_05','shot_10'):
        results.append(normal('paid_v3_trouble_sequential_'+shot,TROUBLE,[shot]))
    return {'case':'paid_v3_trouble_sequential','passed':True,
            'jobs':[row['job_id'] for row in results],
            'provider_tasks':[task for row in results for task in row['provider_tasks']],
            'videos':[video for row in results for video in row['videos']]}


def cancelled():
    case=None
    try:
        case,plan,manifest,_=start_case(GESTURE);jid=submit(case,plan,manifest,GESTURE['shot_id']);wait_accepted(jid)
        with db.tx() as cur:status=media.cancel(cur,case['cid'],jid)
        if status!='cancelling':raise RuntimeError('Running paid job did not enter cancelling')
        result=wait_job(jid,PROVIDER_TIMEOUT);rows=attempts(jid)
        if result['status']!='cancelled' or len(rows)!=1 or rows[0]['state'] not in {'completed','failed'}:
            raise RuntimeError('Cancelled provider task did not reconcile exactly once')
        return {'case':'paid_cancel_after_acceptance','passed':True,'job_id':jid,'provider_task':rows[0]['task_id'],'terminal':rows[0]['state']}
    finally:cleanup(case)


def restarted():
    case=None
    try:
        case,plan,manifest,_=start_case(GESTURE);jid=submit(case,plan,manifest,GESTURE['shot_id']);rows=wait_accepted(jid)
        subprocess.run(['systemctl','restart','updream-video-ds-generation-worker.service','updream-video-ds-generation-worker@2.service'],check=True,timeout=30)
        result=wait_job(jid,PROVIDER_TIMEOUT);final=attempts(jid)
        if result['status']!='completed' or len(final)!=1:raise RuntimeError('Worker restart replayed or lost the provider task')
        videos=probe_assets(case,jid,1)
        return {'case':'paid_restart_after_acceptance','passed':True,'job_id':jid,'provider_task':rows[0]['task_id'],'videos':videos}
    finally:cleanup(case)


def generation_changed():
    first=None
    try:
        first,plan,manifest,_=start_case(GESTURE);jid=submit(first,plan,manifest,GESTURE['shot_id']);old=wait_accepted(jid)
        with db.tx() as cur:media.cancel(cur,first['cid'],jid)
        stopped=wait_job(jid,PROVIDER_TIMEOUT)
        if stopped['status']!='cancelled' or len(attempts(jid))!=1:raise RuntimeError('Old generation was not stopped and reconciled once')
    finally:cleanup(first)
    changed={**GESTURE,'slots':{'Slot_Dancer':'char_doubao'},'characters':('char_doubao',),
             'topic':'改变想法：改成豆包在夜景天台跟随前景手势跳舞'}
    next_result=normal('paid_generation_change_mind_replacement',changed)
    return {'case':'paid_generation_change_mind','passed':True,'stopped_provider_task':old[0]['task_id'],
            'replacement_job_id':next_result['job_id'],'replacement_provider_tasks':next_result['provider_tasks'],
            'videos':next_result['videos']}


def wait_sandbox(jid,timeout=240):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute('SELECT status,phase,sandbox_id FROM media_jobs WHERE id=%s AND is_deleted=0',(jid,));row=cur.fetchone()
        if row and row['status']=='running' and row['sandbox_id']:return row
        time.sleep(1)
    raise TimeoutError('Sandbox edit did not start')


def wait_sandbox_cleanup(jid,timeout=300):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute('SELECT phase,sandbox_id FROM media_jobs WHERE id=%s AND is_deleted=0',(jid,));row=cur.fetchone()
            cur.execute("SELECT COUNT(*) n FROM sandbox_allocation_attempts WHERE job_id=%s AND state<>'retired' AND is_deleted=0",(jid,));active=cur.fetchone()['n']
        if row and row['phase']=='done' and not active:return
        time.sleep(2)
    raise TimeoutError('Sandbox cleanup did not finish')


def sandbox_case(selector,*,restart=False,update=False):
    case=None
    try:
        items=select_items((('shared','platform'),('shared','shared_assets')));case=create_case(items)
        spec={'protocol_version':2,'title':'中途控制真机剪辑','instruction':'先使用 shell 执行 sleep 45，再回复“第一版剪辑计划已完成”。',
              'input_mode':'none','input_refs':[],'result_mode':'text','expected_artifacts':[],'harness':'deepseek'}
        result=media.submit(case['cid'],case['lease'],case['tid'],'agent_edit','',spec);jid=result['job_id']
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s AND is_deleted=0",(case['tid'],));materials.release(cur,'turn',case['tid'])
        started=wait_sandbox(jid);revision=None
        if update:
            follow=db.ident()
            with db.tx() as cur:
                cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status,root_turn_id,root_queued_at) VALUES(%s,%s,%s,%s,'user',%s,'running',%s,UNIX_TIMESTAMP(NOW(6))*1000)",
                            (follow,case['cid'],case['uid'],follow,db.encode({'text':'改变想法：不要第一版，改成第二版文字方案'}),follow))
                reply=sandbox_agents.update(cur,case['cid'],follow,jid,'改变想法：停止原来的表述，最终只回复“第二版剪辑计划已完成”。',[],extra={'result_mode':'text','input_refs':[]})
                cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(follow,))
            if reply['status']!='accepted':raise RuntimeError('Mid-edit update was not accepted')
            revision=reply['revision']
        if restart:
            subprocess.run(['systemctl','restart','updream-video-ds-edit-worker.service','updream-video-ds-edit-worker@2.service'],check=True,timeout=30)
        final=wait_job(jid,PROVIDER_TIMEOUT)
        if final['status']!='completed':raise RuntimeError('Sandbox edit did not recover: '+json.dumps(final['result'],ensure_ascii=False)[:1000])
        wait_sandbox_cleanup(jid)
        with db.tx() as cur:
            cur.execute('SELECT revision,execution_revision FROM sandbox_agent_jobs WHERE job_id=%s',(jid,));revisions=cur.fetchone()
            cur.execute('SELECT COUNT(*) n FROM sandbox_allocation_attempts WHERE job_id=%s',(jid,));allocations=cur.fetchone()['n']
        if update and revisions['execution_revision']!=revisions['revision']:raise RuntimeError('Updated edit revision was not executed')
        return {'case':selector,'passed':True,'job_id':jid,'sandbox_id':started['sandbox_id'],'updates':revisions,
                'allocation_attempts':allocations,'requested_revision':revision}
    finally:cleanup(case)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,default=DATA/'real-paid-matrix.json')
    parser.add_argument('--case',action='append',default=[]);args=parser.parse_args();require_enabled()
    cases=(
        ('paid_v3_seawater_single',lambda:normal('paid_v3_seawater_single',SINGLE)),
        ('paid_v3_trouble_batch',trouble_batch),
        ('paid_v3_trouble_sequential',trouble_sequential),
        ('paid_duplicate_confirmation',lambda:normal('paid_duplicate_confirmation',GESTURE,replay=True)),
        ('paid_cancel_after_acceptance',cancelled),
        ('paid_restart_after_acceptance',restarted),
        ('paid_generation_change_mind',generation_changed),
        ('paid_edit_restart_mid_execution',lambda:sandbox_case('paid_edit_restart_mid_execution',restart=True)),
        ('paid_edit_change_mind',lambda:sandbox_case('paid_edit_change_mind',update=True)),
    );results=[]
    if args.case:
        unknown=set(args.case)-{selector for selector,_ in cases}
        if unknown:raise ValueError('Unknown paid case selector: '+repr(sorted(unknown)))
        cases=tuple(item for item in cases if item[0] in set(args.case))
    try:
        for selector,run in cases:
            try:result=run();results.append(result);print(json.dumps(result,ensure_ascii=False),flush=True)
            except Exception as error:
                result={'case':selector,'passed':False,'error_type':type(error).__name__,'error':str(error)[:2000]}
                results.append(result);print(json.dumps(result,ensure_ascii=False),flush=True);raise
    finally:
        report={'status':'passed' if len(results)==len(cases) and all(row['passed'] for row in results) else 'failed','results':results}
        args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')


if __name__=='__main__':main()
