"""No-mock V3 director routing, native QC and exact-reference video audit."""

import argparse
import json
import os
from pathlib import Path
import tempfile
import time

from shared import db,library_paths,materials,media,workspace_projection
from shared.business import run_cli
from shared.objects import ObjectStore
from shared.settings import DATA
from run_real_material_shoot import cleanup,create_case,select_items,wait_job
from run_real_user_chaos_matrix import Client,database_rows,public_text


TIMEOUT=int(os.getenv('XIAOBAI_REAL_USER_TIMEOUT','420'))


def emit(name,**evidence):
    value={'case':name,'passed':True,**evidence};print(json.dumps(value,ensure_ascii=False),flush=True);return value


def prepare_huaqiang_case():
    case=create_case(select_items());store=ObjectStore()
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder,library_paths.pinned_task('turn',case['tid'],case['cid']):
        workspace=Path(folder)/case['cid'];workspace.mkdir()
        plan=run_cli(['plan-init','--blueprint','bp_huaqiang_maigua','--variant','original_dub_swap',
            '--slots-json','{"Slot_Buyer":"char_doubao","Slot_Seller":"char_dafeiyu"}',
            '--enable-audio','true','--aspect-ratio','16:9','--hook-title','V3 导演扩展真机'],workspace)
        state_path=workspace/'runs'/plan['run_id']/'run_state.json';state=json.loads(state_path.read_text())
        shot=next(item for item in state['video_shots'] if item['shot_id']=='shot_03')
        if not shot.get('source_clip_local') or not Path(shot['source_clip_local']).is_file():raise RuntimeError('shot_03 source is unavailable')
        # Use the immutable source clip as a deterministic generated-take fixture.
        # This tests exact references and orchestration without paid generation.
        shot['generated_local_path']=shot['source_clip_local'];shot['status']='completed'
        state_path.write_text(json.dumps(state,ensure_ascii=False,indent=2)+'\n')
        manifest=store.snapshot(workspace,portable=True)
    with db.tx() as cur:
        cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s AND is_deleted=0',
                    (db.encode(manifest),plan['run_id'],case['cid']))
        workspace_projection.replace(cur,case['cid'],manifest)
    return case,plan['run_id']


def finish_seed(case):
    with db.tx() as cur:
        cur.execute("UPDATE turns SET status='completed',mtime=NOW(6) WHERE id=%s AND is_deleted=0",(case['tid'],))
        materials.release(cur,'turn',case['tid'])
        cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL,director_turn_id=NULL WHERE id=%s',(case['cid'],))


def wait_conversation(case,*,require_job=True):
    deadline=time.monotonic()+TIMEOUT;seen=False;quiet=0
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute("SELECT status,kind FROM media_jobs WHERE conversation_id=%s AND is_deleted=0 ORDER BY pk_id",(case['cid'],));jobs=cur.fetchall()
            cur.execute("SELECT status,source FROM turns WHERE conversation_id=%s AND is_deleted=0 ORDER BY sequence_id",(case['cid'],));turns=cur.fetchall()
        seen=seen or bool(jobs)
        active=any(row['status'] in {'queued','running'} for row in [*jobs,*turns])
        if (seen or not require_job) and not active:
            quiet+=1
            if quiet>=2:return turns,jobs
        else:quiet=0
        time.sleep(1)
    raise TimeoutError('V3 director extension case did not become idle')


def director_native_tool_first():
    client=Client().start('v3-native-tool-first')
    try:
        client.message('我想拍华强买瓜。请先检查素材馆，只告诉我有没有现成方案和大致结构；不要联网，不要建立方案，也不要提交任何生成。','native-'+db.ident()[:12])
        client.wait_idle(TIMEOUT);turns,jobs,_=database_rows(client);text=public_text(client.events())
        if turns[-1]['status']!='completed' or jobs:raise RuntimeError('local catalog question created background work')
        if '华强' not in text or not any(word in text for word in ('现成','方案','8','八')):raise RuntimeError('director did not return the local blueprint summary')
        return emit('director_native_tool_first',conversation_id=client.cid,jobs=0,visible_chars=len(text))
    finally:client.cleanup()


def director_extract_qc_continuation():
    case=None
    try:
        case,run_id=prepare_huaqiang_case();finish_seed(case)
        with db.tx() as cur:
            request='qc-'+db.ident()[:12]
            db.enqueue(cur,case['cid'],'user:'+request,'user',{'text':'请从当前方案 shot_03 抽几帧做成联系表给我看。使用现成的镜头抽帧能力，不要写自定义代码。'})
        turns,jobs=wait_conversation(case)
        kinds=[row['kind'] for row in jobs]
        if kinds!=['extract_qc'] or jobs[0]['status']!='completed':raise RuntimeError('director did not use the native extract_qc tool: '+repr(jobs))
        with db.tx() as cur:
            cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s AND kind='job.completed' AND ref_type='job' AND ref_id=(SELECT id FROM media_jobs WHERE conversation_id=%s AND kind='extract_qc' AND is_deleted=0 ORDER BY pk_id DESC LIMIT 1) ORDER BY seq DESC LIMIT 1",(case['cid'],case['cid']));completed=cur.fetchone()
            cur.execute("SELECT e.seq FROM conversation_events e JOIN turns t ON t.id=e.turn_id WHERE e.conversation_id=%s AND e.kind='assistant.message' AND t.source='media' AND e.seq>%s ORDER BY e.seq LIMIT 1",(case['cid'],completed['seq']));summary=cur.fetchone()
            cur.execute('SELECT checkpoint FROM conversations WHERE id=%s',(case['cid'],));checkpoint=db.decode(cur.fetchone()['checkpoint'])
            cur.execute("SELECT COUNT(*) n FROM assets WHERE conversation_id=%s AND media_type LIKE 'image/%%' AND is_deleted=0",(case['cid'],));images=cur.fetchone()['n']
        if not summary or not checkpoint or not images:raise RuntimeError('QC result did not resume and summarize the original session')
        return emit('director_extract_qc_continuation',conversation_id=case['cid'],run_id=run_id,job_kind=kinds[0],images=images,media_callback=True)
    finally:cleanup(case)


def exact_reference_video_audit():
    case=None
    try:
        case,run_id=prepare_huaqiang_case()
        result=media.submit(case['cid'],case['lease'],case['tid'],'video_read',run_id,
                            {'source':'shot_03','mode':'qc_audit','expected_character_count':2,'title':'精确参考图视频验收'})
        finish_seed(case);row=wait_job(result['job_id'],TIMEOUT)
        if row['status']!='completed':raise RuntimeError('video audit failed: '+json.dumps(row.get('result'),ensure_ascii=False)[:1000])
        # video_read always schedules a director receipt. Wait for that receipt
        # before deleting the owned test conversation and its queue projection.
        wait_conversation(case)
        report=row['result'] or {};errors=report.get('engine_errors') or []
        if any('Blocked local' in item or '参考图未附带' in item or "has no attribute 'get'" in item for item in errors):
            raise RuntimeError('exact reference audit rejected a valid package: '+repr(errors))
        if not str(report.get('engine') or '').endswith(':decision_rubric'):raise RuntimeError('decision rubric did not complete')
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s AND kind='job.progress' AND is_deleted=0 ORDER BY seq",(case['cid'],result['job_id']))
            stages=[(db.decode(item['payload']) or {}).get('stage') for item in cur.fetchall()]
        repeated={stage:stages.count(stage) for stage in ('video_preparing','video_analyzing','video_inference','video_reviewing') if stages.count(stage)>1}
        if repeated:raise RuntimeError('video audit repeated a full VLM phase cycle: '+repr(repeated))
        return emit('exact_reference_video_audit',conversation_id=case['cid'],job_id=result['job_id'],engine=report['engine'],engine_errors=len(errors),stages=stages)
    finally:cleanup(case)


def director_edit_script_continuation():
    case=None
    try:
        case,run_id=prepare_huaqiang_case();finish_seed(case)
        with db.tx() as cur:
            request='edit-'+db.ident()[:12]
            db.enqueue(cur,case['cid'],'user:'+request,'user',{'text':
                '请使用当前方案内现成的 run_edit_script 专用工具运行一个零积分 Python 报告任务。脚本必须精确使用：import edit_kit; edit_kit.report({"summary":"专用剪辑链路正常"})。output_target=report，不交付文件，不要使用通用 run_sandbox_task。'})
        turns,jobs=wait_conversation(case)
        kinds=[row['kind'] for row in jobs]
        if kinds!=['edit_script'] or jobs[0]['status']!='completed':raise RuntimeError('director did not use native edit_script: '+repr(jobs))
        with db.tx() as cur:
            cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s AND kind='job.completed' AND ref_type='job' AND ref_id=(SELECT id FROM media_jobs WHERE conversation_id=%s AND kind='edit_script' AND is_deleted=0 ORDER BY pk_id DESC LIMIT 1) ORDER BY seq DESC LIMIT 1",(case['cid'],case['cid']));completed=cur.fetchone()
            cur.execute("SELECT e.seq FROM conversation_events e JOIN turns t ON t.id=e.turn_id WHERE e.conversation_id=%s AND e.kind='assistant.message' AND t.source='media' AND e.seq>%s ORDER BY e.seq LIMIT 1",(case['cid'],completed['seq']));summary=cur.fetchone()
            cur.execute('SELECT checkpoint FROM conversations WHERE id=%s',(case['cid'],));checkpoint=db.decode(cur.fetchone()['checkpoint'])
        if not summary or not checkpoint:raise RuntimeError('edit_script did not resume the latest director session')
        return emit('director_edit_script_continuation',conversation_id=case['cid'],run_id=run_id,job_kind=kinds[0],media_callback=True)
    finally:cleanup(case)


CASES={fn.__name__:fn for fn in (director_native_tool_first,director_extract_qc_continuation,
    exact_reference_video_audit,director_edit_script_continuation)}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--case',choices=sorted(CASES),required=True);args=parser.parse_args()
    if os.getenv('XIAOBAI_RUN_REAL_USER_CHAOS')!='1':raise RuntimeError('Set XIAOBAI_RUN_REAL_USER_CHAOS=1 for real DSH/VLM cases')
    CASES[args.case]()


if __name__=='__main__':main()
