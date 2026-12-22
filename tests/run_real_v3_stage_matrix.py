"""No-mock real-machine coverage for every V3 adapter stage."""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

from shared import db,library_paths,materials,media,workspace_projection,script_confirmation
from shared.business import run_cli
from shared.catalog_service import get_located,search
from shared.objects import ObjectStore
from shared.settings import DATA
from api.studio import pinned_view

from run_real_material_shoot import create_case,select_items,cleanup,require_enabled,seed_parent,complete_seed
from shared.runtime_config import value
from v3_stage_journal import StageJournal, wall_deadline, TOTAL_SECONDS

MAX_RESULT_BYTES = 256 * 1024


def wait_job(jid, timeout, *, case, kind):
    """Read one original job, withholding an oversized JSON value in SQL."""
    if type(timeout) not in (int, float) or not 0 < timeout <= 1200:
        raise ValueError('Invalid stage job wait budget')
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        with db.tx() as cur:
            cur.execute('SELECT id,conversation_id,owner_id,turn_id,kind,status,phase, '
                        'COALESCE(OCTET_LENGTH(result),0) AS result_bytes, '
                        'CASE WHEN OCTET_LENGTH(result)<=%s THEN result ELSE NULL END AS result '
                        'FROM media_jobs FORCE INDEX (uk_media_id) WHERE id=%s AND is_deleted=0 LIMIT 1',
                        (MAX_RESULT_BYTES, jid))
            row = cur.fetchone()
        if not row or (row['id'], row['conversation_id'], row['owner_id'], row['turn_id'], row['kind']) != (
                jid, case['cid'], case['uid'], case['tid'], kind):
            raise RuntimeError('Original stage media job missing or identity changed')
        size = row['result_bytes']
        if type(size) is not int or not 0 <= size <= MAX_RESULT_BYTES:
            raise RuntimeError('Original stage job result exceeds byte bound: ' + str(size))
        state = (row['status'], row['phase'])
        if state != last:
            print(json.dumps({'job_id': jid, 'status': state[0], 'phase': state[1]}, ensure_ascii=False), flush=True)
            last = state
        if row['status'] in {'completed', 'failed', 'cancelled'}:
            row['result'] = db.decode(row['result']) if row['result'] is not None else None
            return row
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(3, remaining))
    raise TimeoutError('Original stage media job did not reach a terminal state')


def finish_turn(case, tid, journal):
    if tid != case['tid']:
        raise ValueError('Original turn identity mismatch')
    journal.invoke('complete_turn', dict(case), lambda: complete_seed(case))


def new_turn(case, text, journal):
    """Parent -> old completed turn -> parent CAS -> new turn -> material refs."""
    tid, lease = db.ident(), db.ident()
    original = {**case, 'new_tid': tid, 'new_lease': lease, 'text': text}
    def change():
        from shared.errors import Cancelled
        with db.tx() as cur:
            seed_parent(cur, case)
            cur.execute("SELECT id FROM turns FORCE INDEX (uk_turn_id) WHERE id=%s AND conversation_id=%s "
                        "AND owner_id=%s AND status='completed' AND cancel_requested IS NULL "
                        "AND is_deleted=0 LIMIT 1 FOR UPDATE", (case['tid'], case['cid'], case['uid']))
            if not cur.fetchone():
                raise Cancelled()
            cur.execute("UPDATE conversations SET lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR,director_turn_id=%s "
                        "WHERE id=%s AND owner_id=%s AND lease=%s AND director_turn_id=%s "
                        "AND lease_until>NOW(6) AND director_cancel_requested IS NULL AND is_deleted=0",
                        (lease, tid, case['cid'], case['uid'], case['lease'], case['tid']))
            if cur.rowcount != 1:
                raise db.LeaseLost()
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status,root_turn_id,root_queued_at) "
                        "VALUES(%s,%s,%s,%s,'user',%s,'running',%s,UNIX_TIMESTAMP(NOW(6))*1000)",
                        (tid,case['cid'],case['uid'],tid,db.encode({'text':text}),tid))
            materials.pin_runtime_dependencies(cur,case['cid'],'turn',tid)
        return {'tid': tid, 'lease': lease}
    changed = journal.invoke('new_turn', original, change, lambda result: result)
    case.update(changed)
    return tid


def submit_and_wait(case, kind, run_id, args, journal, timeout=1200):
    original = {**case, 'kind': kind, 'run_id': run_id, 'args': args}
    result = journal.invoke('media_submit', original,
                           lambda: media.submit(case['cid'],case['lease'],case['tid'],kind,run_id,args),
                           lambda returned: {'job_id': returned['job_id']})
    finish_turn(case,case['tid'],journal)
    row = wait_job(result['job_id'],timeout,case=case,kind=kind)
    journal.report['operations'][-2]['terminal'] = {'job_id': result['job_id'], 'status': row['status']}
    journal.save()
    if row['status'] != 'completed':
        # Do not expose provider bodies in stdout; original job retains its full result.
        raise RuntimeError(kind + ' original job did not complete: ' + str(row['status']))
    return result['job_id'],row['result'] or {}


def wait_cleanup(case, jid, timeout=300):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute('SELECT phase FROM media_jobs WHERE id=%s AND conversation_id=%s AND is_deleted=0',
                        (jid,case['cid']));row=cur.fetchone()
            cur.execute("SELECT id,state FROM sandbox_allocation_attempts FORCE INDEX (uk_allocation_attempt) WHERE job_id=%s ORDER BY attempt_no LIMIT 65",(jid,))
            attempts=cur.fetchall()
        if len(attempts)>=65:
            raise RuntimeError('Original sandbox attempt sentinel exceeded; retain fixture')
        if row and row['phase']=='done' and attempts and all(item['state']=='retired' for item in attempts):return
        time.sleep(2)
    raise TimeoutError('Agent sandbox cleanup did not finish')


def stage_limits():
    names = ('VIDEO_REVIEW_TIMEOUT_SECONDS', 'VIDEO_REVIEW_MAX_OUTPUT_TOKENS',
             'DISCOVERY_TIMEOUT_SECONDS', 'REFERENCE_ANALYSIS_MODEL_CALL_LIMIT',
             'REFERENCE_ANALYSIS_TIMEOUT_SECONDS', 'SANDBOX_REQUEST_BUDGET', 'SANDBOX_TOKEN_BUDGET',
             'SANDBOX_TASK_SECONDS', 'SANDBOX_PREPARATION_SECONDS', 'SANDBOX_CAPACITY')
    from shared.discovery_models import MAX_CALLS, MAX_OUTPUT_TOKENS
    return {'discovery_model_calls': MAX_CALLS, 'discovery_output_tokens': MAX_OUTPUT_TOKENS,
            'video_review_model_calls': 1, 'effective_configuration': {name: value(name) for name in names},
            'media_submissions': {'video_read': 1, 'reference_discover': 1, 'reference_analyze': 1, 'agent_edit': 1},
            'total_wall_seconds': TOTAL_SECONDS, 'per_job_wait_seconds': 1200, 'sandbox_cleanup_wait_seconds': 300,
            'final_cleanup_wait_seconds': 300, 'cli_calls': 8, 'post_assemble_cli_timeout_seconds': 600,
            'other_cli_timeout_seconds': 45,
            'job_result_max_bytes': MAX_RESULT_BYTES, 'job_poll_seconds': 3,
            'scope': 'No generation calls or generation quote; model and sandbox costs remain real',
            'sandbox_attempt_rows': 64, 'sandbox_poll_seconds': 2}


def discovery_evidence(result):
    """Validate the existing completed partial-result contract, never failed jobs."""
    partial = result.get('partial_result')
    if partial is not True:
        assert partial is False and result.get('warning_count') == 0 and result.get('warnings') == []
        return {'partial_result': False, 'warnings': []}
    messages = {
        'discovery_source_unavailable': {'部分检索来源未能返回可用结果', '参考网站暂时限制了访问频率',
            'B 站要求额外验证，部分搜索请求未能返回结果',
            'B 站安全风控拒绝了视频详情请求（HTTP 412）', 'B 站拒绝了视频详情请求（HTTP 412），具体原因未确认',
            '参考网站暂时拒绝了访问请求', '参考网站暂时无法提供服务', '暂时无法读取部分参考来源'},
        'discovery_image_unavailable': {'部分参考图片未能下载或通过校验'},
        'discovery_filter_unavailable': {'图片智能筛选未完成，保留原候选顺序'},
        'discovery_preview_unavailable': {'参考图拼图未能生成，仍可查看单张图片'},
    }
    warnings = result.get('warnings'); count = result.get('warning_count')
    assert isinstance(warnings, list) and 1 <= len(warnings) <= 16
    assert type(count) is int and count > 0
    for warning in warnings:
        assert isinstance(warning, dict) and warning.get('code') in messages
        assert warning.get('phase') == 'reference_research' and warning.get('side_effect_state') == 'none'
        assert warning.get('retryable') is False and warning.get('message') in messages[warning['code']]
        assert warning.get('guidance') == '可继续选择已返回的候选；需要补充时由用户决定新的检索或上传'
        assert type(warning.get('count')) is int and warning['count'] > 0
        assert isinstance(warning.get('reference'), str) and len(warning['reference']) == 32
    assert sum(item['count'] for item in warnings) <= count
    message = result.get('user_message'); rule = result.get('next_action_rule')
    assert isinstance(message, str) and len(message) <= 1000
    assert message.endswith('你可以提供参考链接、上传素材，或补充作品名和版本。')
    assert '不能据此判断没有匹配结果' in message or '现有结果可能不完整' in message
    assert isinstance(rule, str) and len(rule) <= 16000
    assert rule.startswith('先向用户说明 user_message 中未完成的部分和原因；不能断言不存在相关素材，也不要自动重复模型请求。')
    assert result.get('status') not in {'no_image_found', 'no_reliable_result'}
    # Only public fixed fields are copied; raw upstream responses are not evidence here.
    fields = ('code', 'phase', 'side_effect_state', 'retryable', 'message', 'guidance', 'reference', 'count')
    return {'partial_result': True, 'warning_count': count, 'user_message': message,
            'warnings': [{key: item[key] for key in fields} for item in warnings]}


def analysis_request(asset_id):
    from shared import video_analysis
    request = dict(asset_id=asset_id,user_confirmed=True,creative_goal='拆解手势舞镜头',max_shots=4)
    video_analysis.validate(dict(action='create',**request))
    return request


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,help='New report in an owned private DATA directory; existing files are refused')
    parser.add_argument('--process-log',action='append',default=[],type=Path)
    parser.add_argument('--without-public-discovery',action='store_true',
                        help='Run only the nine stages independent of public search. No discovery receipt is emitted.')
    args=parser.parse_args(argv)
    require_enabled()
    uid,cid,tid,lease=(db.ident() for _ in range(4))
    original={'uid':uid,'cid':cid,'tid':tid,'lease':lease,'username':'real-material-'+uid[:12]}
    limits = stage_limits()
    if args.without_public_discovery:
        limits['media_submissions']['reference_discover'] = 0
        limits['discovery_model_calls'] = 0
        limits['discovery_output_tokens'] = 0
    journal=StageJournal(args.output,original,limits,without_public_discovery=args.without_public_discovery)
    from v3_stage_capture import StageCapture, measurements, reported
    if args.process_log:
        journal.audit=StageCapture(args.process_log,journal.output,without_public_discovery=args.without_public_discovery)
    def cli(command,*pos,**options):
        return journal.observed(command[0],lambda:run_cli(command,*pos,**options))
    print(json.dumps({'event':'stage_matrix.evidence','output':str(journal.output)}),flush=True)
    case=None;results=[];current='adapter_catalog_real';error=None
    deadline=wall_deadline();deadline.__enter__()
    try:
        journal.start(current)
        items=select_items((('shared','platform'),('shared','shared_assets'),('blueprint','bp_gesture_control_dance'),('character','char_dafeiyu')))
        case=journal.invoke('create_fixture',original,lambda:create_case(items,original_identity=original),lambda result:dict(result))
        catalog=journal.observed('catalog.search',lambda:search('手指舞',['blueprint'],{},5,0))
        candidates=catalog['results']
        assert 1<=len(candidates)<=5 and any(row['id']=='bp_gesture_control_dance' for row in candidates), 'Expected template missing from bounded search results'
        detail,item_id,item_version=journal.observed('catalog.get_located',lambda:get_located('blueprint','bp_gesture_control_dance'));assert len(detail['slots'])==3
        results.append(journal.record(current,top=candidates[0]['id'],matched_ids=[row['id'] for row in candidates],item_id=item_id,item_version=item_version))

        current='adapter_plan_real'
        journal.start(current)
        store=ObjectStore()
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder,library_paths.pinned_task('turn',case['tid'],case['cid']):
            workspace=Path(folder)/case['cid'];workspace.mkdir()
            plan=cli(['plan-init','--blueprint','bp_gesture_control_dance','--variant','gesture_7s',
                '--slots-json','{"Slot_Dancer":"char_dafeiyu"}','--aspect-ratio','9:16','--enable-audio','false',
                '--conversation-id',case['cid'],'--hook-title','V3 全阶段真机'],workspace)
            assert plan['schema_version']=='video_agent.run_state/v6' and not plan['missing_gaps'];run_id=plan['run_id']
            plan=cli(['plan-patch','--run-id',run_id,'--stage','shot_states','--payload-json','{"shot_states":{"shot_02":"skip"}}'],workspace)
            assert next(shot for shot in plan['video_shots'] if shot['shot_id']=='shot_02')['shot_state']=='skip'
            results.append(journal.record('adapter_plan_real',run_id=run_id,shots=len(plan['video_shots'])))

            current='adapter_preprocess_real'
            journal.start(current)
            prep=cli(['media-preprocess','--run-id',run_id,'--shots','shot_01','--dry-run'],workspace)
            results.append(journal.record('adapter_preprocess_real',keys=sorted(prep)[:10]))
            current='adapter_style_frame_real'
            journal.start(current)
            frame=cli(['extract-style-frame','--run-id',run_id,'--source','shot_01','--timestamp-sec','0.5','--frame-id','real_stage_frame'],workspace)
            assert Path(frame['local_path']).is_file();results.append(journal.record('adapter_style_frame_real',frame_id=frame['frame_id']))
            current='adapter_post_assemble_real'
            journal.start(current)
            post=cli(['post-assemble','--run-id',run_id,'--resolution','480p','--fallback-source'],workspace,editing=True,timeout=600)
            output=Path(post.get('output_video') or post.get('video_path') or post.get('mp4_path'));assert output.is_file()
            cli(['plan-patch','--run-id',run_id,'--stage','subtitles','--payload-json',
                '{"hook_title":"不同题材竖屏验证","subtitles":[{"shot_id":"shot_01","start_ms":200,"end_ms":1800,"text":"这是一条通用字幕"}]}'],workspace)
            vertical=cli(['post-assemble','--run-id',run_id,'--editing-preset','edit_douyin_hook_frame','--resolution','480p','--fallback-source'],workspace,editing=True,timeout=600)
            assert 'douyin_hook_banner' in vertical['burned_overlays'] and any(item=='libass' or item.startswith('png_subtitles(') for item in vertical['burned_overlays'])
            results.append(journal.record('adapter_post_assemble_real',bytes=output.stat().st_size,vertical_overlays=vertical['burned_overlays']))
            source=next(shot for shot in plan['video_shots'] if shot['shot_id']=='shot_01')['source_clip_local'];source_path=Path(source);assert source_path.is_file()
            source_ref=journal.invoke('attach_source', {'cid':case['cid'],'path':str(source_path),'bytes':source_path.stat().st_size},
                                      lambda:ObjectStore.attachments().put(source_path),lambda ref:{'object_fingerprint':db.fingerprint(ref)})
            current_plan=cli(['run-get','--run-id',run_id],workspace)
            prepared_script=script_confirmation.prepare(current_plan)
            measured=measurements(output)
            manifest=journal.invoke('snapshot_workspace',{'cid':case['cid'],'run_id':run_id},
                                    lambda:store.snapshot(workspace,portable=True),lambda result:{'manifest_fingerprint':db.fingerprint(result),'entries':len(result)})
            selected_output=output.resolve().relative_to(workspace.resolve()).as_posix()
            assert selected_output in manifest, 'Exact selected output missing from immutable workspace'

        current='adapter_run_view_real'
        journal.start(current)
        asset_id=db.ident()
        def publish_workspace():
            with db.tx() as cur:
                seed_parent(cur,case)
                cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s AND is_deleted=0',(db.encode(manifest),run_id,case['cid']))
                workspace_projection.replace(cur,case['cid'],manifest)
                script_confirmation.sync(cur,case['cid'],prepared_script)
                cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'stage-source.mp4','video/mp4',%s)",(asset_id,case['cid'],db.encode(source_ref)))
                cur.execute('SELECT * FROM conversations WHERE id=%s',(case['cid'],));conversation=cur.fetchone()
            return conversation
        conversation=journal.invoke('publish_workspace', {**case,'run_id':run_id,'asset_id':asset_id,'manifest_fingerprint':db.fingerprint(manifest)},
                                    publish_workspace,lambda result:{'conversation_id':result['id']})
        with library_paths.pinned_conversation(case['cid']):view=journal.observed('pinned_view',lambda:pinned_view(conversation,case['cid'],run_id))
        assert view['run_id']==run_id and view['readable_shots']
        assert view['script_confirmed'] is False and view['script_confirmation_version']==prepared_script['content_hash']
        results.append(journal.record('adapter_run_view_real',artifacts=len(view['artifacts']),script_confirmed=False))

        current='adapter_video_read_real'
        journal.start(current)
        video_jid,video_result=submit_and_wait(case,'video_read',run_id,{'asset_id':asset_id,'mode':'understand','expected_character_count':1,'title':'真实视频理解'},journal)
        results.append(journal.record('adapter_video_read_real',job_id=video_jid,result_keys=sorted(video_result)[:12]))

        if not args.without_public_discovery:
            current='adapter_reference_discover_real'
            journal.start(current)
            new_turn(case,'查找手势控舞公开视频参考',journal)
            discover_jid,discover=submit_and_wait(case,'reference_discover','',{'query':'手势控舞','scope':'bilibili','max_candidates':3,'title':'真实参考发现'},journal)
            results.append(journal.record('adapter_reference_discover_real',job_id=discover_jid,
                                          candidates=len(discover.get('video_candidates') or []),**discovery_evidence(discover)))

        current='adapter_reference_analyze_real'
        journal.start(current)
        new_turn(case,'确认分析我上传的视频',journal)
        analyze_jid,analysis=submit_and_wait(case,'reference_analyze','',analysis_request(asset_id),journal)
        results.append(journal.record('adapter_reference_analyze_real',job_id=analyze_jid,result_keys=sorted(analysis)[:12]))

        current='adapter_agent_report_real'
        journal.start(current)
        new_turn(case,'请核验指定视频的尺寸和文件字节数，返回实测报告',journal)
        edit_jid,edit_result=submit_and_wait(case,'agent_edit',run_id,{
            'instruction':'请实测所选视频的像素宽高和文件字节数，自行选择工具。完成后在 edit_kit.finish_task 的 summary 中仅填写“{宽}x{高}, {大小}字节”。将花括号连同其中的内容替换为实测十进制整数，不加千位分隔符。',
            'title':'实际环境报告','input_mode':'selected','result_mode':'text','expected_artifacts':[],
            'input_refs':[{'ref':'workspace:'+selected_output,'role':'source'}]},journal)
        wait_cleanup(case,edit_jid)
        if journal.audit:
            journal.audit.record_sql(case['cid'])
        if not reported(edit_result,measured):
            raise ValueError('Original sandbox report differs from FFprobe or file length')
        results.append(journal.record('adapter_agent_report_real',job_id=edit_jid,verified=True,**measured))
    except BaseException as caught:
        error=caught
        raise
    finally:
        deadline.__exit__(None,None,None)
        journal.finalize(case,cleanup,error)


if __name__=='__main__':main()
