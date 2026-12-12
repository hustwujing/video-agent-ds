"""No-mock real-machine coverage for every V3 adapter stage."""

import json
from pathlib import Path
import sys
import tempfile
import time

from shared import db,library_paths,materials,media,workspace_projection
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
    raise TimeoutError('edit-script sandbox cleanup did not finish')


def main():
    case=None;results=[]
    try:
        items=select_items((('shared','platform'),('shared','shared_assets'),('blueprint','bp_gesture_control_dance'),('character','char_genshin_hutao')))
        case=create_case(items)
        catalog=search('手指舞',['blueprint'],{},5,0);assert catalog['results'][0]['id']=='bp_gesture_control_dance'
        detail,item_id,item_version=get_located('blueprint','bp_gesture_control_dance');assert len(detail['slots'])==3
        results.append(emit('adapter_catalog_real',top=catalog['results'][0]['id'],item_id=item_id,item_version=item_version))

        store=ObjectStore()
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder,library_paths.pinned_task('turn',case['tid'],case['cid']):
            workspace=Path(folder)/case['cid'];workspace.mkdir()
            plan=run_cli(['plan-init','--blueprint','bp_gesture_control_dance','--variant','gesture_7s',
                '--slots-json','{"Slot_Dancer":"char_genshin_hutao"}','--aspect-ratio','9:16','--enable-audio','false',
                '--conversation-id',case['cid'],'--hook-title','V3 全阶段真机'],workspace)
            assert plan['schema_version']=='video_agent.run_state/v2' and not plan['missing_gaps'];run_id=plan['run_id']
            plan=run_cli(['plan-patch','--run-id',run_id,'--stage','shot_states','--payload-json','{"shot_states":{"shot_02":"skip"}}'],workspace)
            assert next(shot for shot in plan['video_shots'] if shot['shot_id']=='shot_02')['shot_state']=='skip'
            results.append(emit('adapter_plan_real',run_id=run_id,shots=len(plan['video_shots'])))

            prep=run_cli(['media-preprocess','--run-id',run_id,'--shots','shot_01','--dry-run'],workspace)
            results.append(emit('adapter_preprocess_real',keys=sorted(prep)[:10]))
            frame=run_cli(['extract-style-frame','--run-id',run_id,'--source','shot_01','--timestamp-sec','0.5','--frame-id','real_stage_frame'],workspace)
            assert Path(frame['local_path']).is_file();results.append(emit('adapter_style_frame_real',frame_id=frame['frame_id']))
            post=run_cli(['post-assemble','--run-id',run_id,'--resolution','480p','--fallback-source'],workspace,editing=True,timeout=600)
            output=Path(post.get('output_video') or post.get('video_path') or post.get('mp4_path'));assert output.is_file()
            run_cli(['plan-patch','--run-id',run_id,'--stage','subtitles','--payload-json',
                '{"hook_title":"不同题材竖屏验证","subtitles":[{"shot_id":"shot_01","start_ms":200,"end_ms":1800,"text":"这是一条通用字幕"}]}'],workspace)
            vertical=run_cli(['post-assemble','--run-id',run_id,'--editing-preset','edit_douyin_hook_frame','--resolution','480p','--fallback-source'],workspace,editing=True,timeout=600)
            assert 'douyin_hook_banner' in vertical['burned_overlays'] and any(item=='libass' or item.startswith('png_subtitles(') for item in vertical['burned_overlays'])
            results.append(emit('adapter_post_assemble_real',bytes=output.stat().st_size,vertical_overlays=vertical['burned_overlays']))
            source=next(shot for shot in plan['video_shots'] if shot['shot_id']=='shot_01')['source_clip_local'];source_path=Path(source);assert source_path.is_file()
            source_ref=ObjectStore.attachments().put(source_path)
            manifest=store.snapshot(workspace,portable=True)

        asset_id=db.ident()
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s AND is_deleted=0',(db.encode(manifest),run_id,case['cid']))
            workspace_projection.replace(cur,case['cid'],manifest)
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'stage-source.mp4','video/mp4',%s)",(asset_id,case['cid'],db.encode(source_ref)))
            cur.execute('SELECT * FROM conversations WHERE id=%s',(case['cid'],));conversation=cur.fetchone()
        with library_paths.pinned_conversation(case['cid']):view=pinned_view(conversation,case['cid'],run_id)
        assert view['run_id']==run_id and view['readable_shots'];results.append(emit('adapter_run_view_real',artifacts=len(view['artifacts'])))

        video_jid,video_result=submit_and_wait(case,'video_read',run_id,{'asset_id':asset_id,'mode':'understand','expected_character_count':1,'title':'真实视频理解'})
        results.append(emit('adapter_video_read_real',job_id=video_jid,result_keys=sorted(video_result)[:12]))

        new_turn(case,'查找手势控舞公开视频参考')
        discover_jid,discover=submit_and_wait(case,'reference_discover','',{'query':'手势控舞','scope':'bilibili','max_candidates':3,'title':'真实参考发现'})
        results.append(emit('adapter_reference_discover_real',job_id=discover_jid,candidates=len(discover.get('video_candidates') or [])))

        new_turn(case,'确认分析我上传的视频')
        analyze_jid,analysis=submit_and_wait(case,'reference_analyze','',{'asset_id':asset_id,'user_confirmed':True,'creative_goal':'拆解手势舞镜头','max_shots':4,'title':'真实参考分析'})
        results.append(emit('adapter_reference_analyze_real',job_id=analyze_jid,result_keys=sorted(analysis)[:12]))

        new_turn(case,'执行一份只返回报告的剪辑脚本')
        selected_output='runs/'+run_id+'/outputs/'+output.name
        code=("import edit_kit\n"
              f"source=edit_kit.require_input(suffix={output.name!r})\n"
              "info=edit_kit.probe(source)\n"
              "edit_kit.progress(0.5,'正在验证授权输入与报告链路')\n"
              "edit_kit.report({'summary':'真实报告链路完成','input_bytes':info['size_bytes']})\n")
        edit_jid,edit_result=submit_and_wait(case,'edit_script',run_id,{'language':'python','code':code,'title':'真实报告脚本',
            'output_target':'report','timeout_sec':90,'upload_ids':[],'workspace_paths':[selected_output],'expected_artifacts':[]})
        wait_cleanup(edit_jid);results.append(emit('adapter_edit_script_report_real',job_id=edit_jid,execution=bool(edit_result.get('execution'))))
    except Exception as error:
        print(json.dumps({'case':'adapter_stage_failure','passed':False,'error_type':type(error).__name__,'error':str(error)[:2000]},ensure_ascii=False),flush=True)
        raise
    finally:
        cleanup(case)
        target=DATA/'real-v3-stage-matrix.json';target.write_text(json.dumps({'status':'passed' if len(results)==10 else 'failed','results':results},ensure_ascii=False,indent=2)+'\n')


if __name__=='__main__':main()
