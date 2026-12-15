"""No-mock real-machine coverage for every V3 adapter stage."""

import argparse
import json
import os
from pathlib import Path
import sys
import stat
import tempfile
import time

from shared import db,library_paths,materials,media,workspace_projection,script_confirmation
from shared.business import run_cli
from shared.catalog_service import get_located,search
from shared.objects import ObjectStore
from shared.settings import DATA
from api.studio import pinned_view

from run_real_material_shoot import create_case,select_items,wait_job,cleanup


def emit(case,**evidence):
    value={'case':case,'passed':True,**evidence};print(json.dumps(value,ensure_ascii=False),flush=True);return value


def finish_turn(case,tid):
    with db.tx() as cur:
        cur.execute("UPDATE turns SET status='completed',mtime=NOW(6) WHERE id=%s AND is_deleted=0",(tid,))
        materials.release(cur,'turn',tid)


def new_turn(case,text):
    tid,lease=db.ident(),db.ident()
    with db.tx() as cur:
        cur.execute("UPDATE conversations SET lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR,director_turn_id=%s WHERE id=%s AND is_deleted=0",
                    (lease,tid,case['cid']))
        cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status,root_turn_id,root_queued_at) VALUES(%s,%s,%s,%s,'user',%s,'running',%s,UNIX_TIMESTAMP(NOW(6))*1000)",
                    (tid,case['cid'],case['uid'],tid,db.encode({'text':text}),tid))
        materials.pin_runtime_dependencies(cur,case['cid'],'turn',tid)
    case.update(tid=tid,lease=lease);return tid


def submit_and_wait(case,kind,run_id,args,timeout=1200):
    result=media.submit(case['cid'],case['lease'],case['tid'],kind,run_id,args);finish_turn(case,case['tid'])
    row=wait_job(result['job_id'],timeout)
    if row['status']!='completed':raise RuntimeError(kind+' failed: '+json.dumps(row['result'],ensure_ascii=False)[:2000])
    return result['job_id'],row['result'] or {}


def wait_cleanup(jid,timeout=300):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute('SELECT phase FROM media_jobs WHERE id=%s AND is_deleted=0',(jid,));row=cur.fetchone()
            cur.execute("SELECT COUNT(*) n FROM sandbox_allocation_attempts WHERE job_id=%s AND state<>'retired' AND is_deleted=0",(jid,));active=cur.fetchone()['n']
        if row and row['phase']=='done' and not active:return
        time.sleep(2)
    raise TimeoutError('Agent sandbox cleanup did not finish')


def report_file(path=None):
    """Reserve a new private report before any fixture or external work."""
    data=Path(DATA).resolve()
    if path is None:
        base=data/'real-machine-results';base.mkdir(parents=True,exist_ok=True)
        if base.resolve()!=base:raise ValueError('Default report directory must not be symlinked')
        target=Path(tempfile.mkdtemp(prefix='v3-stage-matrix-',dir=base))/'report.json'
    else:
        target=Path(path).absolute()
        if not target.is_relative_to(data) or target.resolve()!=target:
            raise ValueError('Report must be an unsymlinked private path under DATA')
        target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    parent=target.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid!=os.getuid() or parent.st_mode&0o077:
        raise ValueError('Report directory must be owned and private')
    fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    return target,os.fdopen(fd,'w',encoding='utf-8')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,help='New report in an owned private DATA directory; existing files are refused')
    args=parser.parse_args(argv)
    output,target=report_file(args.output)
    print(json.dumps({'event':'stage_matrix.evidence','output':str(output)}),flush=True)
    case=None;results=[];current='adapter_catalog_real';business_failed=False
    try:
        items=select_items((('shared','platform'),('shared','shared_assets'),('blueprint','bp_gesture_control_dance'),('character','char_genshin_hutao')))
        case=create_case(items)
        catalog=search('手指舞',['blueprint'],{},5,0)
        candidates=catalog['results']
        assert 1<=len(candidates)<=5 and any(row['id']=='bp_gesture_control_dance' for row in candidates), 'Expected template missing from bounded search results'
        detail,item_id,item_version=get_located('blueprint','bp_gesture_control_dance');assert len(detail['slots'])==3
        results.append(emit(current,top=candidates[0]['id'],matched_ids=[row['id'] for row in candidates],item_id=item_id,item_version=item_version))

        current='adapter_plan_real'
        store=ObjectStore()
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder,library_paths.pinned_task('turn',case['tid'],case['cid']):
            workspace=Path(folder)/case['cid'];workspace.mkdir()
            plan=run_cli(['plan-init','--blueprint','bp_gesture_control_dance','--variant','gesture_7s',
                '--slots-json','{"Slot_Dancer":"char_genshin_hutao"}','--aspect-ratio','9:16','--enable-audio','false',
                '--conversation-id',case['cid'],'--hook-title','V3 全阶段真机'],workspace)
            assert plan['schema_version']=='video_agent.run_state/v6' and not plan['missing_gaps'];run_id=plan['run_id']
            plan=run_cli(['plan-patch','--run-id',run_id,'--stage','shot_states','--payload-json','{"shot_states":{"shot_02":"skip"}}'],workspace)
            assert next(shot for shot in plan['video_shots'] if shot['shot_id']=='shot_02')['shot_state']=='skip'
            results.append(emit('adapter_plan_real',run_id=run_id,shots=len(plan['video_shots'])))

            current='adapter_preprocess_real'
            prep=run_cli(['media-preprocess','--run-id',run_id,'--shots','shot_01','--dry-run'],workspace)
            results.append(emit('adapter_preprocess_real',keys=sorted(prep)[:10]))
            current='adapter_style_frame_real'
            frame=run_cli(['extract-style-frame','--run-id',run_id,'--source','shot_01','--timestamp-sec','0.5','--frame-id','real_stage_frame'],workspace)
            assert Path(frame['local_path']).is_file();results.append(emit('adapter_style_frame_real',frame_id=frame['frame_id']))
            current='adapter_post_assemble_real'
            post=run_cli(['post-assemble','--run-id',run_id,'--resolution','480p','--fallback-source'],workspace,editing=True,timeout=600)
            output=Path(post.get('output_video') or post.get('video_path') or post.get('mp4_path'));assert output.is_file()
            run_cli(['plan-patch','--run-id',run_id,'--stage','subtitles','--payload-json',
                '{"hook_title":"不同题材竖屏验证","subtitles":[{"shot_id":"shot_01","start_ms":200,"end_ms":1800,"text":"这是一条通用字幕"}]}'],workspace)
            vertical=run_cli(['post-assemble','--run-id',run_id,'--editing-preset','edit_douyin_hook_frame','--resolution','480p','--fallback-source'],workspace,editing=True,timeout=600)
            assert 'douyin_hook_banner' in vertical['burned_overlays'] and any(item=='libass' or item.startswith('png_subtitles(') for item in vertical['burned_overlays'])
            results.append(emit('adapter_post_assemble_real',bytes=output.stat().st_size,vertical_overlays=vertical['burned_overlays']))
            source=next(shot for shot in plan['video_shots'] if shot['shot_id']=='shot_01')['source_clip_local'];source_path=Path(source);assert source_path.is_file()
            source_ref=ObjectStore.attachments().put(source_path)
            current_plan=run_cli(['run-get','--run-id',run_id],workspace)
            prepared_script=script_confirmation.prepare(current_plan)
            manifest=store.snapshot(workspace,portable=True)

        current='adapter_run_view_real'
        asset_id=db.ident()
        with db.tx() as cur:
            owned=db.fence(cur,case['cid'],case['lease'])
            assert owned['owner_id']==case['uid']
            cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s AND is_deleted=0',(db.encode(manifest),run_id,case['cid']))
            workspace_projection.replace(cur,case['cid'],manifest)
            script_confirmation.sync(cur,case['cid'],prepared_script)
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'stage-source.mp4','video/mp4',%s)",(asset_id,case['cid'],db.encode(source_ref)))
            cur.execute('SELECT * FROM conversations WHERE id=%s',(case['cid'],));conversation=cur.fetchone()
        with library_paths.pinned_conversation(case['cid']):view=pinned_view(conversation,case['cid'],run_id)
        assert view['run_id']==run_id and view['readable_shots']
        assert view['script_confirmed'] is False and view['script_confirmation_version']==prepared_script['content_hash']
        results.append(emit('adapter_run_view_real',artifacts=len(view['artifacts']),script_confirmed=False))

        current='adapter_video_read_real'
        video_jid,video_result=submit_and_wait(case,'video_read',run_id,{'asset_id':asset_id,'mode':'understand','expected_character_count':1,'title':'真实视频理解'})
        results.append(emit('adapter_video_read_real',job_id=video_jid,result_keys=sorted(video_result)[:12]))

        current='adapter_reference_discover_real'
        new_turn(case,'查找手势控舞公开视频参考')
        discover_jid,discover=submit_and_wait(case,'reference_discover','',{'query':'手势控舞','scope':'bilibili','max_candidates':3,'title':'真实参考发现'})
        results.append(emit('adapter_reference_discover_real',job_id=discover_jid,candidates=len(discover.get('video_candidates') or [])))

        current='adapter_reference_analyze_real'
        new_turn(case,'确认分析我上传的视频')
        analyze_jid,analysis=submit_and_wait(case,'reference_analyze','',{'asset_id':asset_id,'user_confirmed':True,'creative_goal':'拆解手势舞镜头','max_shots':4,'title':'真实参考分析'})
        results.append(emit('adapter_reference_analyze_real',job_id=analyze_jid,result_keys=sorted(analysis)[:12]))

        current='adapter_agent_report_real'
        new_turn(case,'请核验指定视频的尺寸和文件字节数，返回实测报告')
        selected_output='runs/'+run_id+'/outputs/'+output.name
        edit_jid,edit_result=submit_and_wait(case,'agent_edit',run_id,{
            'instruction':'核验所选视频的尺寸和文件字节数，返回实测报告。由沙箱 Agent 自行选择工具和实现。',
            'title':'实际环境报告','input_mode':'selected','result_mode':'text',
            'input_refs':[{'ref':'workspace:'+selected_output,'role':'source'}]})
        wait_cleanup(edit_jid);results.append(emit('adapter_agent_report_real',job_id=edit_jid,execution=bool(edit_result.get('execution'))))
    except Exception as error:
        business_failed=True
        print(json.dumps({'case':current,'passed':False,'error_type':type(error).__name__,'error':str(error)[:2000]},ensure_ascii=False),flush=True)
        raise
    finally:
        try:
            cleanup_complete=cleanup(case)
            raw=json.dumps({'status':'passed' if len(results)==10 and cleanup_complete and not business_failed else 'failed',
                            'cleanup_complete':cleanup_complete,'results':results},ensure_ascii=False,indent=2)+'\n'
            if len(raw.encode())>256*1024:raise ValueError('Stage matrix report exceeds byte budget')
            target.write(raw)
        finally:
            target.close()


if __name__=='__main__':main()
