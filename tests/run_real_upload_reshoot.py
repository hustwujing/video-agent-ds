"""Paid real-machine reshoot from a user-uploaded video and user-uploaded character image."""
import argparse
import json
import os
import sys
from pathlib import Path
import tempfile

from shared import db,library_paths
from shared.objects import ObjectStore
from shared.settings import DATA

from run_real_material_shoot import create_case,select_items,submit,wait_job,verify,cleanup,require_enabled


def upload_fixture_assets(case,items):
    by_slug={item['slug']:item for item in items};store=ObjectStore.attachments()
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder:
        root=Path(folder);view=root/'view';view.mkdir()
        for item in items:library_paths.attach_item(view,item['id'],item['current_version'])
        video=library_paths.resolve_material_file('blueprints/gesture_control_dance/clips/shot_01.mp4',view=view)
        image=library_paths.resolve_material_file('characters/char_doubao/views/three_view.png',view=view)
        video_ref=store.put(video);image_ref=store.put(image)
    video_id,image_id=db.ident(),db.ident()
    with db.tx() as cur:
        cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'user-source.mp4','video/mp4',%s)",(video_id,case['cid'],db.encode(video_ref)))
        cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'user-character.png','image/png',%s)",(image_id,case['cid'],db.encode(image_ref)))
    return video_id,image_id


def compile_user_reshoot(case,items,video_id,image_id):
    import sys
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
    from tools import Tools
    from shared.workspace import read_state
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder,library_paths.pinned_task('turn',case['tid'],case['cid']) as view:
        workspace=Path(folder)/case['cid'];workspace.mkdir()
        tool=Tools({'id':case['cid'],'lease':case['lease']},{'id':case['tid'],'root_turn_id':case['tid']},workspace,
                   store=ObjectStore(),library_root=view)
        result=tool.call('plan_init',{'blueprint':'free_create','topic':'上传视频指定角色重拍','max_shots':1,
            'asset_ids':[video_id,image_id],'slots':{'Slot_Buyer':{'asset_id':image_id,'name':'用户上传角色'}},
            'enable_audio':False,'aspect_ratio':'16:9','hook_title':'用户角色重拍'})
        run_id=result.get('run_id') or (result.get('view') or {}).get('run_id');state=read_state(workspace,run_id)
        shot=state['video_shots'][0]
        if not shot.get('source_clip_local') or not Path(shot['source_clip_local']).is_file():raise RuntimeError('User video was not bound as the source clip')
        user_refs=[ref for ref in shot.get('ref_images',[]) if ref.get('upload_id')]
        if not user_refs:raise RuntimeError('User character image was not bound to the reshoot')
    with db.tx() as cur:
        cur.execute('SELECT workspace FROM conversations WHERE id=%s',(case['cid'],));manifest=db.decode(cur.fetchone()['workspace']) or {}
    return state,manifest,shot['shot_id'],user_refs


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,default=DATA/'real-upload-reshoot.json');parser.add_argument('--timeout',type=int,default=int(os.getenv('XIAOBAI_REAL_PROVIDER_TIMEOUT','2400')));args=parser.parse_args()
    require_enabled();case=None;report={}
    try:
        items=select_items((('shared','platform'),('shared','shared_assets'),('blueprint','bp_gesture_control_dance'),
                           ('character','char_doubao')))
        case=create_case(items);video_id,image_id=upload_fixture_assets(case,items)
        plan,manifest,shot_id,user_refs=compile_user_reshoot(case,items,video_id,image_id)
        jid=submit(case,plan,manifest,shot_id);result=wait_job(jid,args.timeout);evidence=verify(case,jid,result)
        report={'status':'passed',**evidence,'uploaded_video_asset_id':video_id,'uploaded_character_asset_id':image_id,
                'bound_user_reference_count':len(user_refs)}
    except Exception as error:
        report={'status':'failed','error_type':type(error).__name__,'error':str(error)[:2000]};raise
    finally:
        original_failure=sys.exc_info()[0] is not None
        cleanup_error=None
        try:
            report['cleanup_complete']=cleanup(case)
            if not report['cleanup_complete']:report['status']='failed'
        except Exception as error:
            cleanup_error=error
            report['cleanup_complete']=False;report['status']='failed'
        try:
            args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
            print(json.dumps(report,ensure_ascii=False),flush=True)
        except Exception:
            if not original_failure and cleanup_error is None:raise
        if cleanup_error is not None and not original_failure:raise cleanup_error


if __name__=='__main__':main()
