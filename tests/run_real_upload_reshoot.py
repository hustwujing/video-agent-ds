"""Paid real-machine reshoot from a user-uploaded video and user-uploaded character image."""
import argparse
import asyncio
import time
import os
import sys
from pathlib import Path
import tempfile

from shared import db,library_paths
from shared.objects import ObjectStore
from shared.settings import DATA
from material_shoot_direct import GESTURE_ORIGINALS, ORIGINALS, Unsupported, reshoot_boundary, settings

from run_real_material_shoot import create_case,select_items,submit,wait_job,verify,cleanup,require_enabled


def upload_fixture_assets(case,items, *, gesture=False):
    originals = GESTURE_ORIGINALS if gesture else ORIGINALS
    image_path = ('characters/char_dafeiyu/views/front.png' if gesture
                  else 'characters/char_doubao/views/three_view.png')
    store=ObjectStore.attachments()
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder:
        root=Path(folder);view=root/'view';view.mkdir()
        for item in items:library_paths.attach_item(view,item['id'],item['current_version'])
        video=library_paths.resolve_material_file('blueprints/gesture_control_dance/clips/shot_01.mp4',view=view)
        image=library_paths.resolve_material_file(image_path,view=view)
        expected = {kind:{k:record[k] for k in ('sha256','size')} for kind,record in originals.items()}
        from shared.objects import digest
        if digest(video)!=expected['video'] or digest(image)!=expected['image']:
            raise ValueError('The original gesture clip or character changed. Revalidate before charging.')
        video_ref=store.put(video,expected=expected['video'])
        image_ref=store.put(image,expected=expected['image'])
    video_id,image_id=db.ident(),db.ident()
    from run_real_material_shoot import seed_parent
    with db.tx() as cur:
        seed_parent(cur, case)
        cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'user-source.mp4','video/mp4',%s)",(video_id,case['cid'],db.encode(video_ref)))
        cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'user-character.png','image/png',%s)",(image_id,case['cid'],db.encode(image_ref)))
    return video_id,image_id


def recipe():
    return dict(blueprint='free_create', topic='上传视频指定角色重拍', max_shots=1,
                enable_audio=False, aspect_ratio='16:9', resolution='480p', hook_title='用户角色重拍',
                script_shots=[dict(duration_sec=5, dialogue_mode='none', enable_audio=False,
                                   visual_action='让[参考图1]中的角色按照[参考视频1]的手势动作表演，保持角色外观。')])


def compile_user_reshoot(case,items,video_id,image_id):
    from shared import direct_workspace, direct_video_refs, direct_story
    from shared.runtime_config import value
    from shared.workspace import read_state
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
    from tools import Tools
    choice = settings(case, model='happywan', provider='dashscope')['video']
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder,library_paths.pinned_task('turn',case['tid'],case['cid']) as view:
        workspace=Path(folder)/case['cid'];workspace.mkdir()
        tool=Tools({'id':case['cid'],'lease':case['lease']},{'id':case['tid'],'root_turn_id':case['tid']},workspace,
                   store=ObjectStore(),library_root=view)
        result=tool.call('plan_init',recipe())
        run_id=result.get('run_id') or (result.get('view') or {}).get('run_id')
        shot, = read_state(workspace,run_id)['video_shots']
        target = shot['shot_id']
        bound = tool.call('plan_patch', dict(run_id=run_id,stage='bind_uploads',
            payload=dict(shot_ids=[target],image_reference_asset_id=image_id,video_reference_asset_id=video_id)))
        if (bound.get('reference_visual') != 'image_and_video' or bound.get('reference_audio') is not False
                or bound.get('shot_ids') != [target] or bound.get('cleared') is not False):
            raise RuntimeError('The requested two-attachment edit was not confirmed')
    # The patch only commits a portable object. Do not re-read the previous local compiler cache.
    with db.tx() as cur:
        parent = db.fence(cur,case['cid'],case['lease'])
        if parent['owner_id'] != case['uid'] or parent.get('active_run') != run_id:
            raise RuntimeError('The original workspace changed')
        manifest = db.decode(parent['workspace'])
    state = asyncio.run(direct_workspace.read_state(ObjectStore(),manifest['runs/'+run_id+'/run_state.json'],
                                                   deadline=time.monotonic()+value('TRANSFER_SECONDS')))
    shot, = state['video_shots']
    if (state['run_id'] != run_id or state['plan_version'] != bound['plan_version'] or shot['shot_id'] != target
            or state['generation_settings']['video'] != choice
            or direct_video_refs.attachments(shot) != (image_id, video_id)
            or direct_story._video(state,shot,shot['prompt']).mode != 'dual_reference_to_video'
            or any(tag not in shot['prompt'] for tag in ('[参考图1]', '[参考视频1]'))):
        raise RuntimeError('User character or original source clip missing from the exact reshoot plan')
    return state, manifest, target, [image_id]


def main():
    from legacy_paid_budget import PaidInvocation,credit_limit,bounded_timeout,total_timeout
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path)
    parser.add_argument('--max-credits',type=credit_limit,required=True)
    parser.add_argument('--total-timeout',type=total_timeout)
    parser.add_argument('--consent-original-audio',action='store_true',
                        help='Authorize the bundled H1-D4 original MP4 including its audio stream for HappyWan')
    parser.add_argument('--process-log',action='append',type=Path,default=[])
    parser.add_argument('--timeout',type=bounded_timeout,default=os.getenv('XIAOBAI_REAL_PROVIDER_TIMEOUT','2400'))
    args=parser.parse_args();require_enabled();budget=PaidInvocation(args.output,args.max_credits)
    def shoot():
        case=None
        try:
            items=select_items((('shared','platform'),('shared','shared_assets'),('blueprint','bp_gesture_control_dance'),
                               ('character','char_doubao')))
            case=budget.create_case(items);video_id,image_id=upload_fixture_assets(case,items)
            # Upload IDs and original exact package versions precede plan/paid submission.
            budget.fixture(case).update(uploads=dict(video_id=video_id, image_id=image_id),
                                        original_audio_consent=args.consent_original_audio)
            budget.save()
            plan,manifest,shot_id,user_refs=compile_user_reshoot(case,items,video_id,image_id)
            jid=submit(case,plan,manifest,shot_id,budget=budget);result=wait_job(jid,args.timeout);evidence=verify(
                case,jid,result,budget=budget,expected_entities=('char_doubao','bp_gesture_control_dance'),portrait=False)
            report={'case':'paid_upload_reshoot','passed':True,**evidence,'uploaded_video_asset_id':video_id,
                    'uploaded_character_asset_id':image_id,'bound_user_reference_count':len(user_refs)}
            budget.settle(jid,result['status'])
        finally:
            budget.cleanup(case)
        return report
    try:
        from legacy_shoot_capture import run_verified
        with budget.deadline(args.total_timeout or args.timeout+1800):
            budget.report['active_case']='paid_upload_reshoot'
            budget.report['original_audio_authorization'] = reshoot_boundary(
                consent_original_audio=args.consent_original_audio)
            budget.save()
            run_verified(budget,'paid_upload_reshoot',args.process_log,shoot)
            budget.finish()
    except Unsupported as error:
        budget.failure(error)
        raise SystemExit(1) from None
    except BaseException as error:
        budget.failure(error);raise


if __name__=='__main__':main()
