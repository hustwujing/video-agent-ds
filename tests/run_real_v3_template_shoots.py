"""Paid real-machine shoots for the two blueprints newly introduced by shooting V3."""

import argparse
import json
import os
from pathlib import Path
import tempfile

from shared import db,library_paths,workspace_projection
from shared.business import run_cli
from shared.objects import ObjectStore
from shared.settings import DATA
from material_shoot_direct import Unsupported, template_boundary, settings, CONTROL

from run_real_material_shoot import create_case,select_items,submit,wait_job,verify,cleanup,require_enabled


SCENARIOS=(
    {
        'selector':'paid_v3_gesture_control',
        'blueprint':'bp_gesture_control_dance','variant':'gesture_7s','shot_id':'shot_01',
        'slots':{'Slot_Dancer':'char_dafeiyu'},'topic':'大肥鱼在城市天台跟随前景手势跳舞',
        'aspect_ratio':'9:16','enable_audio':False,'portrait':True,
        'characters':('char_dafeiyu',),
    },
    {
        'selector':'paid_v3_seawater_filter',
        'blueprint':'bp_seawater_filter_rewrite','variant':'filter_highlight','shot_id':'filter_exec_001',
        'slots':{'Slot_Lead':'char_doubao','Slot_Counterpart':'char_dafeiyu',
                 'Slot_Opening_Prop':'一张限量版黄金咖啡兑换券','Slot_Scene':'温暖热闹的法式海滨咖啡馆大厅'},
        'topic':'豆包拒绝黄金咖啡券，只想启动海水过滤器','aspect_ratio':'16:9','enable_audio':True,
        'portrait':False,'characters':('char_doubao','char_dafeiyu'),
    },
)


def compile_plan(case,scenario):
    from shared.workspace import read_state
    frozen = settings(case)
    store=ObjectStore()
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder,library_paths.pinned_task('turn',case['tid'],case['cid']):
        workspace=Path(folder)/case['cid'];workspace.mkdir()
        command = ['plan-init','--blueprint',scenario['blueprint'],'--generation-settings-json',db.encode(frozen)]
        if scenario['blueprint']=='free_create':
            shot = dict(duration_sec=CONTROL['duration_sec'], prompt=scenario['topic'], enable_audio=False,
                        dialogue='', dialogue_mode='none')
            command += ['--max-shots','1','--aspect-ratio',CONTROL['aspect_ratio'],'--resolution',CONTROL['resolution'],
                        '--script-shots-json',db.encode([shot]),'--enable-audio','false']
        else:
            command += ['--variant',scenario['variant'],'--slots-json',db.encode(scenario['slots']),
                        '--topic',scenario['topic'],'--enable-audio','true' if scenario['enable_audio'] else 'false',
                        '--aspect-ratio',scenario['aspect_ratio'],'--hook-title',scenario['topic']]
        plan=read_state(workspace,run_cli(command,workspace)['run_id'])
        if plan.get('generation_settings') != frozen:
            raise ValueError('Compiler changed the original generation selection')
        if plan.get('schema_version')!='video_agent.run_state/v6' or plan.get('missing_gaps'):
            raise RuntimeError('V3 plan did not compile cleanly: '+json.dumps(plan.get('missing_gaps'),ensure_ascii=False))
        shot=next((item for item in plan['video_shots'] if item['shot_id']==scenario['shot_id']),None)
        if not shot:raise RuntimeError('V3 hero shot is unavailable: '+scenario['shot_id'])
        if scenario['blueprint']=='bp_gesture_control_dance':
            if '前景' not in shot.get('prompt','') or not any('手' in text or '前景' in text for text in shot['qc_rubric']['must_keep']):
                raise RuntimeError('Gesture V3 foreground-overlay preservation was not compiled')
        elif scenario['blueprint']=='bp_seawater_filter_rewrite':
            single=scenario.get('expected_cast')=='single'
            script={'items':[{'shot_id':scenario['shot_id'],'speaker':'豆包',
                    'new_dialogue':'这次不要兑换券，我们现在就启动海水过滤器！',
                    'visual_action_note':'豆包独自指向蓝白色海水过滤器并确认启动。' if single else '豆包指向蓝白色海水过滤器，大肥鱼在旁边确认启动。',
                    'prop_refs':['PR_FILTER_BLUE_CLEAN_DESIGN']}]}
            plan=run_cli(['plan-patch','--run-id',plan['run_id'],'--stage','script','--payload-json',db.encode(script)],workspace)
            shot=next(item for item in plan['video_shots'] if item['shot_id']==scenario['shot_id'])
            if plan.get('cast_mode')!=scenario.get('expected_cast','multi') or not any(ref.get('asset_code')=='PR_FILTER_BLUE_CLEAN_DESIGN' for ref in shot.get('ref_images',[])):
                raise RuntimeError('Seawater V3 multi-cast/prop rewrite was not compiled')
        plan=read_state(workspace,plan['run_id'])
        if scenario['blueprint']=='free_create':
            from generation_domain_direct import preflight
            preflight('video', plan, {}, workspace, case)
        manifest=store.snapshot(workspace,portable=True)
    with db.tx() as cur:
        parent=db.fence(cur,case['cid'],case['lease'])
        if parent['owner_id']!=case['uid'] or db.decode(parent['workspace']):
            raise ValueError('Original empty fixture workspace changed')
        cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s AND is_deleted=0',
                    (db.encode(manifest),plan['run_id'],case['cid']))
        workspace_projection.replace(cur,case['cid'],manifest)
    return plan,manifest


def run_scenario(scenario,timeout,budget):
    wanted=[('shared','platform'),('shared','shared_assets'),('blueprint',scenario['blueprint'])]
    wanted.extend(('character',character) for character in scenario['characters'])
    items=select_items(tuple(wanted));case=None
    try:
        case=budget.create_case(items);plan,manifest=compile_plan(case,scenario)
        jid=submit(case,plan,manifest,scenario['shot_id'],budget=budget);result=wait_job(jid,timeout)
        evidence=verify(case,jid,result,expected_entities=(scenario['blueprint'],*scenario['characters']),
                        minimum_packages=len(wanted),portrait=scenario['portrait'],budget=budget)
        budget.settle(jid,result['status'])
        return {'case':scenario['selector'],'passed':True,'blueprint':scenario['blueprint'],**evidence}
    finally:
        budget.cleanup(case)


def main():
    from legacy_paid_budget import PaidInvocation,credit_limit,bounded_timeout,total_timeout
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path)
    parser.add_argument('--max-credits',type=credit_limit,required=True)
    parser.add_argument('--total-timeout',type=total_timeout)
    parser.add_argument('--case',choices=[s['selector'] for s in SCENARIOS])
    parser.add_argument('--process-log',action='append',type=Path,default=[])
    parser.add_argument('--timeout',type=bounded_timeout,default=os.getenv('XIAOBAI_REAL_PROVIDER_TIMEOUT','2400'))
    args=parser.parse_args();require_enabled();budget=PaidInvocation(args.output,args.max_credits)
    try:
        with budget.deadline(args.total_timeout or len(SCENARIOS)*(args.timeout+1200)):
            selected = [s for s in SCENARIOS if not args.case or args.case == s['selector']]
            unsupported = []
            for scenario in selected:
                try:
                    template_boundary(scenario)
                except Unsupported as error:
                    unsupported.append((scenario['selector'],error))
            if unsupported:
                budget.report['preflight'] = [dict(case=key, **error.record) for key,error in unsupported]
                budget.report['active_case'],error = unsupported[0]
                raise error
            for scenario in selected:
                from legacy_shoot_capture import run_verified
                run_verified(budget,scenario['selector'],args.process_log,
                             lambda item=scenario:run_scenario(item,args.timeout,budget))
            budget.finish()
    except Unsupported as error:
        budget.failure(error)
        raise SystemExit(1) from None
    except BaseException as error:
        budget.failure(error);raise


if __name__=='__main__':main()
